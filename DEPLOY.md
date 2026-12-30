# 免费部署到公网（手机/电视用，不打包 APK）

播放器只要能访问一个 M3U 地址就行，所以只需要把这个 HTTP 服务放到一个手机能访问到的地方。下面按「省事程度」排序。

## 方案一：Render 免费 Web Service（推荐，最简单）

免费、不用绑卡、自带 HTTPS 固定域名。

| 项 | 限制 |
|---|---|
| 资源 | 512 MB 内存 / 0.1 CPU（本服务实测内存占用 < 60 MB，够用） |
| 休眠 | 15 分钟无访问会休眠，下次访问约 1 分钟唤醒 |
| 额度 | 每月 750 实例小时（整月常开 744 h，刚好够） |
| 磁盘 | 临时文件系统，重启/休眠后 `data/` 重建，频道序号会重新排 |

步骤：

1. 在 GitHub 建一个仓库（public），上传这些文件：
   `app.py`、`requirements.txt`、`render.yaml`、`config.example.ini`、`README.md`
   **不要上传 `config.ini`**（里面有后台密码）。
2. 打开 Render 控制台 → **New → Blueprint** → 选这个仓库 → 填环境变量 `ADMIN_PASSWORD`（必填）→ Apply。
   也可以 **New → Web Service** 手动建：Runtime 选 Python，Build Command 填 `echo no-deps`，Start Command 填 `python3 app.py`，环境变量加 `ADMIN_PASSWORD`。
3. 部署完成后拿到 `https://<你的服务名>.onrender.com`。程序会自动读取 Render 注入的 `RENDER_EXTERNAL_URL` 作为 `BASE_URL`，订阅里的 `/play/...` 地址自动变成公网域名。
4. 播放器订阅 `https://<服务名>.onrender.com/live.m3u`（或 `/live.txt`），后台 `https://<服务名>.onrender.com/admin`。
5. 防休眠（可选）：用 cron-job.org 免费定时任务每 10 分钟 GET 一次 `/health`，整月刚好在 750 h 额度内。休眠后首次访问要等约 1 分钟，有的播放器会超时，重试一次即可。

## 方案二：KataBump 免费容器

- 0€ 永久：308 MB 内存 / 716 MB NVMe / 25% CPU，**每 4 天需要手动续期一次**
- 上传 `app.py`，环境变量填 `ADMIN_PASSWORD`；端口由平台注入 `PORT`，程序已兼容
- 平台分配公网地址，国内访问通常比 Render 快
- 官网：<https://katabump.com>

## 方案三：家里设备 + 免费内网穿透（不休眠）

- 旧手机 / NAS / 软路由 / 树莓派 / 常开的电脑上 `python3 app.py`
- 用 Cloudflare Tunnel（`cloudflared`）或 Tailscale Funnel 暴露成固定 HTTPS 地址，免费
- 优点：不休眠、数据在自己手里；缺点：家里设备要常开、占用上行带宽

## 方案四：Oracle Cloud Always Free ARM VM（最稳但最麻烦）

- 永久免费、24 小时在线，1 GB 内存的 VM 足够
- 要绑卡注册、自己配 systemd + 防火墙 + 安全组，折腾成本最高

## 提醒

- 免费平台的服务条款通常禁止侵权/滥用内容，别公开传播订阅地址
- 上游源是第三方 IPTV 聚合地址，随时可能失效，重要的话换成自己的源
