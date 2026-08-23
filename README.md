# 家庭局域网监控系统

部署在 Armbian 盒子（192.168.3.29）上的轻量监控方案：USB 摄像头实时预览（带时间水印）+ H.264 压缩录像 + 24 小时循环覆盖，全自动运行。

## 系统架构

```
USB 摄像头 (/dev/video1, MJPEG 720p)
        │
        ▼
   ffmpeg 单进程（解码一次 → drawtext 时间水印 → split 分两路）
        ├── 录像路: fps=15 → libx264 ultrafast crf26 → 分段 MP4 → 希捷盘 recordings/
        └── 预览路: 缩放 640x360 fps=12 → MJPEG → Python Web 服务（浏览器广播）
                                      │
                                      ▼
                    浏览器访问 http://192.168.3.29:8080
                    （实时画面 + 历史录像列表）
```

- **时间水印**：画面右上角烧录实时时间（白字半透明黑底），预览与录像都有，具证据效力
- **H.264 压缩录像**：体积约为 MJPEG 流复制的 1/4（实测 ~5.6Mbps，24h ≈ 60GB），浏览器原生可播
- **分辨率取舍（实测依据）**：盒子 1080p 转码仅 0.78 倍速跟不上实时，720p 达 0.99 倍速故采集 720p；摄像头实际帧率约 17fps（非标称 30），15fps 录像几乎无损
- **纯标准库**：Python 3.9 无第三方依赖，唯一外部依赖是 ffmpeg（drawtext 用的 DejaVu 字体系统自带）
- **三层自愈**：应用内看门狗（断流 15 秒重启采集）→ 应用 supervisor（ffmpeg 退出 3 秒拉起）→ systemd（应用崩溃 5 秒拉起 + 开机自启）

## 文件清单

| 文件 | 远端位置 | 说明 |
|---|---|---|
| `app.py` | `/home/gfdr/surveillance/app.py` | 主程序（采集调度 + Web 服务 + 清理线程） |
| `config.ini` | `/home/gfdr/surveillance/config.ini` | 全部可调参数 |
| `surveillance.service` | `/etc/systemd/system/surveillance.service` | systemd 服务单元 |
| `deploy.sh` | —（本地一键部署脚本） | 重新部署/升级时使用 |
| 日志 | `/home/gfdr/surveillance/logs/app.log` | 运行日志（自动轮转） |
| 录像 | `/mnt/seagate/surveillance/recordings/` | MP4 分段，文件名即开始时间 |

## 使用说明

### 看实时画面

局域网内任何设备浏览器打开：

```
http://192.168.3.29:8080
```

页面上半部分是实时画面（640×360 MJPEG 流，12fps，延迟约 0.5 秒），右上角显示采集状态、帧率、磁盘剩余、在线人数；画面右上角有实时时间水印。

客户端方式（VLC / PotPlayer）：打开网络串流地址 `http://192.168.3.29:8080/live.mjpg`

### 看历史录像

页面下半部分是录像列表（新→旧），点 **播放** 直接在浏览器看（H.264，所有浏览器原生支持，可拖动进度条），点 **下载** 保存到本地。

- 每 10 分钟一段，文件名格式 `20260822_173851.mp4`（年月日_时分秒 = 该段开始时间）
- 录像规格：1280×720 / 15fps / H.264 / 带时间水印
- **只保留最近 24 小时**，超时自动删除（每分钟检查一次）
- 磁盘剩余不足 20GB 时自动从最旧录像开始删（水位保护）
- 正在写入的当前段（列表第一个）浏览器可能无法播放，等它写满 10 分钟关闭后即可正常播放；也可通过 Samba 共享用 PotPlayer/VLC 直接打开
- 录像也可走之前搭好的 Samba 共享访问：`\\192.168.3.29\seagate` → `surveillance/recordings/`（账号密码同 SSH）

### 存储占用参考

实测码率约 5.6 Mbps（720p15 H.264 ultrafast crf26，夜间噪点多的场景），**24 小时约 60GB**。希捷盘 931GB，余量非常充足——如需更长保留期，可把 `retention_hours` 调到 240（10 天，约 600GB）。

## 常用运维命令

```bash
# 查看服务状态
ssh -i ~/.ssh/id_ed25519 gfdr@192.168.3.29 "systemctl status surveillance"

# 查看实时日志
ssh -i ~/.ssh/id_ed25519 gfdr@192.168.3.29 "tail -f ~/surveillance/logs/app.log"

# 重启服务（改了 config.ini 之后）
ssh -i ~/.ssh/id_ed25519 gfdr@192.168.3.29 "echo '密码' | sudo -S systemctl restart surveillance"

# 停止 / 禁用
sudo systemctl stop surveillance      # 停止
sudo systemctl disable surveillance   # 取消开机自启
```

## 配置调整（config.ini）

| 参数 | 默认值 | 说明 |
|---|---|---|
| `width/height` | 1280×720 | 采集分辨率（勿改 1080p：实测转码跟不上实时） |
| `encoder` | x264 | `x264`=压缩+水印；`copy`=流复制无水印（CPU 最低、体积大 4 倍、部分浏览器放不了） |
| `watermark` | true | 时间水印开关（仅 x264 模式有效） |
| `fontsize` | 30 | 水印字号 |
| `record_fps` | 15 | 录像帧率（摄像头实际 ~17fps，再低可省 CPU） |
| `crf` | 26 | H.264 质量，调大=体积更小画质更差（建议 24-30） |
| `preset` | ultrafast | x264 速度预设，勿改慢（盒子算力极限） |
| `preview_width/height` | 640×360 | 预览分辨率 |
| `preview_fps` | 12 | 预览帧率 |
| `segment_seconds` | 600 | 单段时长，改小则分段更碎、单段损坏损失更小 |
| `retention_hours` | 24 | 录像保留时长（现在体积小，可调到 240=10 天） |
| `min_free_gb` | 20 | 磁盘水位保护阈值 |
| `port` | 8080 | Web 端口；改后需同步调整 ufw 规则 |
| `watchdog_seconds` | 15 | 断流判定时间 |

改完执行 `sudo systemctl restart surveillance` 生效。

## 部署步骤（全新重装时）

1. 目标机安装 ffmpeg：`sudo apt-get install -y ffmpeg`
2. 上传文件：`scp app.py config.ini gfdr@192.168.3.29:~/surveillance/`
3. 安装服务：
   ```bash
   sudo cp surveillance.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now surveillance
   ```
4. 防火墙放行（仅局域网）：`sudo ufw allow from 192.168.3.0/24 to any port 8080 proto tcp`
5. 浏览器访问 `http://192.168.3.29:8080` 验证

Windows 本机可直接执行 `deploy.sh` 完成 2-4 步（脚本内 `SUDO_PASSWORD_HERE` 替换为实际密码）。

## 容灾能力（均已实测）

| 故障 | 系统行为 | 恢复方式 |
|---|---|---|
| 断网 | 采集录像不依赖网络，照常进行；仅实时预览暂时不可达 | 网络恢复即可看，零干预 |
| 摄像头被拔 | ffmpeg 退出，supervisor 每 3 秒重试 | 插回后自动恢复 |
| **硬盘被拔** | 挂载守卫 10 秒内停掉采集进程、进入等待，**绝不写入系统盘 eMMC**；网页状态显示"存储盘未挂载" | 插回后 automount + 守卫周期性检测自动恢复录像，零干预 |
| 进程崩溃/被杀 | supervisor 3 秒拉起 ffmpeg；应用崩溃 systemd 5 秒拉起 | 自动 |
| 断流（无帧 15 秒） | 看门狗重启采集进程 | 自动 |
| 断电重启 | systemd 开机自启 + fstab automount（备份 /etc/fstab.bak-20260822） | 自动 |
| 磁盘写满 | 24h 循环覆盖 + 20GB 水位保护 | 自动 |

注：硬盘被拔期间正在写入的那一个分段（≤10 分钟）会损坏丢失，属物理限制；其余录像不受影响。

## 已知特性（非故障）

- **摄像头冷启动**：设备刚插入或前一次进程被强杀后立刻重开，前几秒可能输出坏帧，程序会自动丢弃坏帧并等待正常帧，日志可能出现一次 `No JPEG data found`，随后自愈
- **CPU 与内存**：x264 转码模式 CPU 约 50%（200%/4核）、内存约 240MB，服务限制 MemoryMax=500M；日志中的 `deprecated pixel format` 为无害警告
- **断电损失**：正在写入的当前段（最多 10 分钟）会损坏，已关闭的分段不受影响
- **旧录像过渡**：2026-08-22 晚间之前的分段为 MJPEG 编码（流复制时代），部分浏览器无法在线播放，下载后用 PotPlayer/VLC 可播；24 小时后会自动清理完毕
