#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
局域网监控系统主程序
- 单 ffmpeg 进程读取 USB 摄像头（MJPEG 直出，零转码）
  输出1: segment 分段录像 -> MP4 文件写入移动硬盘
  输出2: mpjpeg 帧流 -> 内置 Web 服务广播给浏览器实时预览
- 内置清理线程：保留最近 N 小时录像 + 磁盘水位保护
- 看门狗：ffmpeg 退出/断流自动重启
仅使用 Python 标准库，无第三方依赖。
"""

import configparser
import logging
import logging.handlers
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.ini")
LOG_DIR = os.path.join(BASE_DIR, "logs")
BOUNDARY = b"--frame"

os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.handlers.RotatingFileHandler(
            os.path.join(LOG_DIR, "app.log"), maxBytes=2 * 1024 * 1024, backupCount=3
        ),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("surveillance")


def load_config():
    cfg = configparser.ConfigParser()
    cfg.read(CONFIG_PATH, encoding="utf-8")
    c = {
        "device": cfg.get("camera", "device", fallback="/dev/video1"),
        "input_format": cfg.get("camera", "input_format", fallback="mjpeg"),
        "width": cfg.getint("camera", "width", fallback=1280),
        "height": cfg.getint("camera", "height", fallback=720),
        "framerate": cfg.getint("camera", "framerate", fallback=30),
        "encoder": cfg.get("video", "encoder", fallback="x264"),
        "watermark": cfg.getboolean("video", "watermark", fallback=True),
        "fontfile": cfg.get("video", "fontfile",
                            fallback="/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"),
        "fontsize": cfg.getint("video", "fontsize", fallback=30),
        "record_fps": cfg.getint("video", "record_fps", fallback=15),
        "crf": cfg.getint("video", "crf", fallback=26),
        "preset": cfg.get("video", "preset", fallback="ultrafast"),
        "preview_width": cfg.getint("video", "preview_width", fallback=640),
        "preview_height": cfg.getint("video", "preview_height", fallback=360),
        "preview_fps": cfg.getint("video", "preview_fps", fallback=12),
        "preview_quality": cfg.getint("video", "preview_quality", fallback=6),
        "rec_dir": cfg.get("record", "dir", fallback="/mnt/seagate/surveillance/recordings"),
        "mount_point": cfg.get("record", "mount_point", fallback="/mnt/seagate"),
        "segment_seconds": cfg.getint("record", "segment_seconds", fallback=600),
        "retention_hours": cfg.getint("record", "retention_hours", fallback=24),
        "min_free_gb": cfg.getint("record", "min_free_gb", fallback=20),
        "client_queue": cfg.getint("stream", "client_queue", fallback=2),
        "host": cfg.get("server", "host", fallback="0.0.0.0"),
        "port": cfg.getint("server", "port", fallback=8080),
        "restart_delay": cfg.getint("recover", "restart_delay", fallback=3),
        "watchdog_seconds": cfg.getint("recover", "watchdog_seconds", fallback=15),
    }
    return c


CFG = load_config()

# ---------------- 全局状态 ----------------
state = {
    "ffmpeg_pid": None,
    "ffmpeg_started_at": None,
    "restart_count": 0,
    "last_frame_at": 0.0,
    "frames_total": 0,
    "fps": 0.0,
    "clients": 0,
    "disk_ready": True,
}
state_lock = threading.Lock()
frame_cond = threading.Condition()
latest_frame = {"jpeg": None, "seq": 0}
stop_event = threading.Event()

HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>家庭监控</title>
<style>
  body { font-family: -apple-system, "Microsoft YaHei", sans-serif; margin:0; background:#f2f4f7; color:#222; }
  header { background:#1f3a5f; color:#fff; padding:12px 20px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; }
  header h1 { font-size:18px; margin:0; }
  #status { font-size:13px; opacity:.9; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:50%; background:#3ddc84; margin-right:6px; }
  .dot.bad { background:#ff5252; }
  main { max-width:1100px; margin:16px auto; padding:0 12px; }
  .card { background:#fff; border-radius:10px; padding:14px; margin-bottom:16px; box-shadow:0 1px 4px rgba(0,0,0,.08); }
  .card h2 { font-size:15px; margin:0 0 10px; color:#1f3a5f; }
  #live { width:100%; max-width:960px; border-radius:6px; background:#000; display:block; margin:0 auto; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { padding:7px 8px; border-bottom:1px solid #eee; text-align:left; }
  th { color:#666; font-weight:600; }
  a { color:#1a73e8; text-decoration:none; }
  a:hover { text-decoration:underline; }
  .muted { color:#999; font-size:12px; }
</style>
</head>
<body>
<header>
  <h1>家庭监控系统</h1>
  <div id="status"><span class="dot" id="dot"></span><span id="stext">连接中…</span></div>
</header>
<main>
  <div class="card">
    <h2>实时画面</h2>
    <img id="live" src="/live.mjpg" alt="实时视频流">
    <p class="muted">MJPEG 实时流 · 若长时间无画面请刷新页面</p>
  </div>
  <div class="card">
    <h2>历史录像（保留最近 <span id="ret">24</span> 小时）</h2>
    <table>
      <thead><tr><th>开始时间</th><th>大小</th><th>播放 / 下载</th></tr></thead>
      <tbody id="recs"><tr><td colspan="3" class="muted">加载中…</td></tr></tbody>
    </table>
  </div>
</main>
<script>
function fmtSize(b){ if(b>1e9) return (b/1e9).toFixed(2)+' GB'; if(b>1e6) return (b/1e6).toFixed(1)+' MB'; return (b/1e3).toFixed(0)+' KB'; }
async function refresh(){
  try {
    const s = await (await fetch('/api/status')).json();
    document.getElementById('dot').className = 'dot' + (s.ffmpeg_running && s.disk_ready ? '' : ' bad');
    document.getElementById('stext').textContent =
      (!s.disk_ready ? '存储盘未挂载，录像暂停等待中' : (s.ffmpeg_running ? '采集中 ' + s.fps.toFixed(1) + ' fps' : '采集异常')) +
      ' · 磁盘剩余 ' + s.disk_free_gb.toFixed(1) + ' GB · 在线 ' + s.clients + ' 人';
    document.getElementById('ret').textContent = s.retention_hours;
    const recs = await (await fetch('/api/recordings')).json();
    const tb = document.getElementById('recs');
    if(!recs.length){ tb.innerHTML = '<tr><td colspan="3" class="muted">暂无录像</td></tr>'; return; }
    tb.innerHTML = recs.map(r => {
      const t = r.name.replace('.mp4','').replace(/(\\d{8})_(\\d{6})/, function(_,d,t2){
        return d.slice(0,4)+'-'+d.slice(4,6)+'-'+d.slice(6,8)+' '+t2.slice(0,2)+':'+t2.slice(2,4)+':'+t2.slice(4,6);
      });
      return '<tr><td>'+t+'</td><td>'+fmtSize(r.size)+'</td><td><a href="/recordings/'+r.name+'" target="_blank">播放</a> · <a href="/recordings/'+r.name+'" download>下载</a></td></tr>';
    }).join('');
  } catch(e){ document.getElementById('dot').className='dot bad'; document.getElementById('stext').textContent='服务连接失败'; }
}
refresh(); setInterval(refresh, 10000);
const img = document.getElementById('live');
img.onerror = () => setTimeout(()=>{ img.src='/live.mjpg?r='+Date.now(); }, 3000);
</script>
</body>
</html>
"""


# ---------------- ffmpeg 采集（录像 + 实时流） ----------------
def disk_mounted():
    """存储盘是否处于挂载状态（防止在挂载点退化成的系统盘目录上录像）。"""
    return os.path.ismount(CFG["mount_point"])


def wait_for_disk():
    """阻塞直到存储盘挂载就绪；期间绝不创建目录、绝不启动录像。"""
    if disk_mounted():
        return
    log.error("存储盘 %s 未挂载（被拔出？），暂停录像，每 10 秒自动检测...",
              CFG["mount_point"])
    with state_lock:
        state["disk_ready"] = False
    while not stop_event.is_set() and not disk_mounted():
        stop_event.wait(10)
    if disk_mounted():
        log.info("存储盘 %s 已就绪，恢复录像", CFG["mount_point"])
        with state_lock:
            state["disk_ready"] = True


def disk_guard():
    """运行中周期性检查：盘被拔掉则立即停掉 ffmpeg（由 supervisor 进入等待）。"""
    while not stop_event.is_set():
        stop_event.wait(10)
        if stop_event.is_set():
            break
        if not disk_mounted():
            with state_lock:
                pid = state["ffmpeg_pid"]
                state["disk_ready"] = False
            if pid:
                log.error("存储盘 %s 丢失，停止采集进程 (pid=%s)，等待磁盘恢复",
                          CFG["mount_point"], pid)
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
        else:
            with state_lock:
                state["disk_ready"] = True


def build_ffmpeg_cmd():
    rec_pattern = os.path.join(CFG["rec_dir"], "%Y%m%d_%H%M%S.mp4")
    base = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-analyzeduration", "5000000",
        "-probesize", "5000000",
        "-f", "v4l2",
        "-input_format", CFG["input_format"],
        "-video_size", f"{CFG['width']}x{CFG['height']}",
        "-framerate", str(CFG["framerate"]),
        "-i", CFG["device"],
    ]
    if CFG["encoder"] == "copy":
        # 流复制模式：零转码（无水印），CPU 最低
        return base + [
            "-c:v", "copy",
            "-f", "segment",
            "-segment_time", str(CFG["segment_seconds"]),
            "-reset_timestamps", "1",
            "-strftime", "1",
            rec_pattern,
            "-c:v", "copy",
            "-f", "mpjpeg",
            "-boundary_tag", "frame",
            "pipe:1",
        ]
    # 转码模式：解码一次 → 水印 → 分两路（H.264 录像 + MJPEG 预览）
    filters = []
    if CFG["watermark"]:
        filters.append(
            "drawtext=fontfile={font}:text='%{{localtime}}':"
            "x=w-tw-12:y=12:fontsize={size}:fontcolor=white:"
            "box=1:boxcolor=black@0.5".format(font=CFG["fontfile"], size=CFG["fontsize"])
        )
    filters.append("null")
    fc = (
        "[0:v]{chain}[v0];"
        "[v0]split=2[vr][vp];"
        "[vr]fps={rfps}[vr2];"
        "[vp]scale={pw}:{ph},fps={pfps}[vp2]"
    ).format(
        chain=",".join(filters),
        rfps=CFG["record_fps"],
        pw=CFG["preview_width"], ph=CFG["preview_height"], pfps=CFG["preview_fps"],
    )
    return base + [
        "-filter_complex", fc,
        # 输出1：H.264 分段录像（体积小约 8-10 倍，浏览器原生可播）
        "-map", "[vr2]",
        "-c:v", "libx264",
        "-preset", CFG["preset"],
        "-crf", str(CFG["crf"]),
        "-f", "segment",
        "-segment_time", str(CFG["segment_seconds"]),
        "-reset_timestamps", "1",
        "-strftime", "1",
        rec_pattern,
        # 输出2：MJPEG 帧流 stdout（实时预览）
        "-map", "[vp2]",
        "-c:v", "mjpeg",
        "-q:v", str(CFG["preview_quality"]),
        "-f", "mpjpeg",
        "-boundary_tag", "frame",
        "pipe:1",
    ]


def ffmpeg_supervisor():
    """保持 ffmpeg 常活；stdout 帧解析在独立线程中完成。"""
    while not stop_event.is_set():
        wait_for_disk()
        if stop_event.is_set():
            break
        os.makedirs(CFG["rec_dir"], exist_ok=True)
        cmd = build_ffmpeg_cmd()
        log.info("启动 ffmpeg: %s", " ".join(cmd))
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0
            )
        except FileNotFoundError:
            log.error("未找到 ffmpeg，请先安装: sudo apt-get install -y ffmpeg")
            time.sleep(10)
            continue
        with state_lock:
            state["ffmpeg_pid"] = proc.pid
            state["ffmpeg_started_at"] = time.time()
            state["last_frame_at"] = time.time()

        reader = threading.Thread(target=frame_reader, args=(proc,), daemon=True)
        err_reader = threading.Thread(target=stderr_reader, args=(proc,), daemon=True)
        reader.start()
        err_reader.start()

        proc.wait()
        log.warning("ffmpeg 退出(code=%s)，%d 秒后重启", proc.returncode, CFG["restart_delay"])
        with state_lock:
            state["ffmpeg_pid"] = None
            state["restart_count"] += 1
        stop_event.wait(CFG["restart_delay"])


def frame_reader(proc):
    """从 ffmpeg stdout 解析 mpjpeg 帧（块缓冲 + 边界重同步，容忍大小写/坏帧）。"""
    out = proc.stdout
    length_re = re.compile(br"content-length:\s*(\d+)", re.IGNORECASE)
    fps_window = []
    buf = b""
    try:
        while not stop_event.is_set():
            chunk = out.read(65536)
            if not chunk:
                return
            buf += chunk
            while True:
                # 找下一帧边界
                bpos = buf.find(BOUNDARY + b"\r\n")
                if bpos < 0:
                    # 保留尾部可能的半个边界
                    buf = buf[-len(BOUNDARY) - 2:]
                    break
                if bpos > 0:
                    buf = buf[bpos:]  # 丢弃边界前的垃圾数据
                hend = buf.find(b"\r\n\r\n", len(BOUNDARY))
                if hend < 0:
                    break  # 头不完整，等更多数据
                m = length_re.search(buf[:hend])
                if not m:
                    # 头部无长度字段，跳到下一个边界重同步
                    buf = buf[len(BOUNDARY):]
                    continue
                size = int(m.group(1))
                fstart = hend + 4
                if size <= 0 or size > 8 * 1024 * 1024:
                    buf = buf[len(BOUNDARY):]
                    continue
                if len(buf) < fstart + size:
                    break  # 帧体不完整，等更多数据
                jpeg = buf[fstart:fstart + size]
                buf = buf[fstart + size:]
                # 仅接受真正的 JPEG 帧（SOI 标记），坏帧直接丢弃
                if not jpeg.startswith(b"\xff\xd8"):
                    continue
                now = time.time()
                fps_window.append(now)
                if len(fps_window) > 60:
                    fps_window.pop(0)
                with frame_cond:
                    latest_frame["jpeg"] = jpeg
                    latest_frame["seq"] += 1
                    frame_cond.notify_all()
                with state_lock:
                    state["last_frame_at"] = now
                    state["frames_total"] += 1
                    if len(fps_window) > 1:
                        state["fps"] = (len(fps_window) - 1) / max(fps_window[-1] - fps_window[0], 1e-6)
    except Exception as e:
        log.error("帧解析异常: %s", e)
    finally:
        try:
            proc.kill()
        except Exception:
            pass


def stderr_reader(proc):
    for line in iter(proc.stderr.readline, b""):
        log.warning("ffmpeg: %s", line.decode("utf-8", "replace").rstrip())


def watchdog():
    """长时间收不到帧则判定断流，杀掉 ffmpeg 由 supervisor 重启。"""
    while not stop_event.is_set():
        stop_event.wait(5)
        with state_lock:
            pid = state["ffmpeg_pid"]
            last = state["last_frame_at"]
        if pid and (time.time() - last) > CFG["watchdog_seconds"]:
            log.error("看门狗: %d 秒无视频帧，重启采集进程 (pid=%s)", CFG["watchdog_seconds"], pid)
            try:
                os.kill(pid, signal.SIGTERM)
                time.sleep(2)
                os.kill(pid, 0)
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                pass


# ---------------- 录像清理（24h 循环覆盖 + 磁盘水位保护） ----------------
def cleaner():
    while not stop_event.is_set():
        try:
            clean_once()
        except Exception as e:
            log.error("清理线程异常: %s", e)
        stop_event.wait(60)


def list_recordings():
    rec_dir = CFG["rec_dir"]
    try:
        files = [
            f for f in os.listdir(rec_dir)
            if f.endswith(".mp4") and os.path.isfile(os.path.join(rec_dir, f))
        ]
    except OSError:
        # 目录不存在或磁盘掉线（EIO），都按"无录像"处理
        return []
    files.sort()
    return files


def clean_once():
    rec_dir = CFG["rec_dir"]
    files = list_recordings()
    if not files:
        return
    now = time.time()
    max_age = CFG["retention_hours"] * 3600
    removed = 0
    remaining = []
    for f in files:
        p = os.path.join(rec_dir, f)
        try:
            age = now - os.path.getmtime(p)
        except OSError:
            continue
        # 正在写入的最新一段不删
        if age > max_age and f != files[-1]:
            try:
                os.remove(p)
                removed += 1
                continue
            except OSError as e:
                log.error("删除失败 %s: %s", p, e)
        remaining.append(f)
    if removed:
        log.info("循环覆盖: 删除过期录像 %d 个", removed)

    # 磁盘水位保护
    min_free = CFG["min_free_gb"] * (1024 ** 3)
    usage = shutil.disk_usage(rec_dir)
    idx = 0
    files = remaining
    while usage.free < min_free and idx < len(files) - 1:
        p = os.path.join(rec_dir, files[idx])
        try:
            os.remove(p)
            log.warning("磁盘水位保护: 删除 %s", files[idx])
        except OSError:
            pass
        idx += 1
        usage = shutil.disk_usage(rec_dir)


# ---------------- HTTP 服务 ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "HomeSurveillance/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            self._send(200, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/live.mjpg":
            self.stream_live()
        elif path == "/api/status":
            self.api_status()
        elif path == "/api/recordings":
            self.api_recordings()
        elif path.startswith("/recordings/"):
            self.serve_recording(path[len("/recordings/"):])
        else:
            self._send(404, b"not found")

    def stream_live(self):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            with state_lock:
                state["clients"] += 1
            last_seq = -1
            while not stop_event.is_set():
                with frame_cond:
                    if latest_frame["seq"] == last_seq:
                        frame_cond.wait(timeout=5)
                    if latest_frame["seq"] == last_seq or latest_frame["jpeg"] is None:
                        continue
                    jpeg = latest_frame["jpeg"]
                    last_seq = latest_frame["seq"]
                self.wfile.write(
                    BOUNDARY + b"\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
                )
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as e:
            log.debug("客户端流断开: %s", e)
        finally:
            with state_lock:
                state["clients"] = max(0, state["clients"] - 1)

    def api_status(self):
        import json
        with state_lock:
            s = dict(state)
        try:
            usage = shutil.disk_usage(CFG["rec_dir"])
            free_gb = usage.free / (1024 ** 3)
        except Exception:
            free_gb = -1
        body = {
            "ffmpeg_running": s["ffmpeg_pid"] is not None,
            "uptime_seconds": int(time.time() - s["ffmpeg_started_at"]) if s["ffmpeg_started_at"] else 0,
            "restart_count": s["restart_count"],
            "fps": s["fps"],
            "clients": s["clients"],
            "disk_free_gb": free_gb,
            "disk_ready": s.get("disk_ready", True),
            "retention_hours": CFG["retention_hours"],
        }
        self._send(200, json.dumps(body).encode(), "application/json; charset=utf-8")

    def api_recordings(self):
        import json
        rec_dir = CFG["rec_dir"]
        items = []
        for f in reversed(list_recordings()):
            try:
                items.append({"name": f, "size": os.path.getsize(os.path.join(rec_dir, f))})
            except OSError:
                pass
        self._send(200, json.dumps(items).encode(), "application/json; charset=utf-8")

    def serve_recording(self, name):
        name = os.path.basename(unquote(name))
        if not name.endswith(".mp4"):
            self._send(403, b"forbidden")
            return
        path = os.path.join(CFG["rec_dir"], name)
        if not os.path.isfile(path):
            self._send(404, b"not found")
            return
        size = os.path.getsize(path)
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as fp:
                fp.seek(start)
                left = length
                while left > 0:
                    chunk = fp.read(min(256 * 1024, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    log.info("配置: %s", {k: v for k, v in CFG.items()})
    threads = [
        threading.Thread(target=ffmpeg_supervisor, daemon=True),
        threading.Thread(target=watchdog, daemon=True),
        threading.Thread(target=cleaner, daemon=True),
        threading.Thread(target=disk_guard, daemon=True),
    ]
    for t in threads:
        t.start()

    server = ThreadingHTTPServer((CFG["host"], CFG["port"]), Handler)
    server.daemon_threads = True

    def shutdown(*_):
        log.info("收到退出信号")
        stop_event.set()
        with state_lock:
            pid = state["ffmpeg_pid"]
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log.info("Web 服务启动: http://%s:%d", CFG["host"], CFG["port"])
    server.serve_forever()


if __name__ == "__main__":
    main()
