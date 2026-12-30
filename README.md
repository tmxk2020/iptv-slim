# iptv-slim · IPTV 订阅服务

轻量 IPTV 订阅服务：定时拉取远程 TXT 源，生成 `/live.txt` 与 `/live.m3u`，支持频道分类开关、有效期与广告跳转，所有配置集中在 `config.ini`。

- 纯 Python 标准库，**零第三方依赖**（`requirements.txt` 为空）
- 单文件 `app.py`，单端口提供全部接口
- 环境变量 > `config.ini` > 内置默认值，便于 Docker / systemd / 云平台部署

## 快速开始

```bash
cp config.example.ini config.ini   # 填写 [auth] admin_password
python3 app.py
# 或指定配置文件
CONFIG_FILE=/etc/iptv/config.ini python3 app.py
```

启动后终端会打印订阅地址与管理后台。首次运行会自动创建 `data/` 目录。

```bash
python3 smoke_test.py     # 本地自测：假上游源 + 接口断言，不依赖外网
```

## 配置项（config.ini）

| 段 | 键 | 说明 | 对应环境变量 |
|---|---|---|---|
| server | `port` | 监听端口，默认 10000 | `PORT` / `SERVER_PORT` / `LOCAL_PORT` |
| server | `base_url` | 对外地址，留空自动用局域网 IP（Render 自动读 `RENDER_EXTERNAL_URL`） | `BASE_URL` |
| server | `public_host` | 仅 base_url 留空时生效 | `PUBLIC_HOST` / `SERVER_IP` |
| server | `data_dir` | 数据目录，默认 `data` | `DATA_DIR` |
| server | `refresh_seconds` | 拉源间隔，默认 120 | `REFRESH_SECONDS` |
| server | `fetch_timeout` | 拉源超时，默认 30 | `FETCH_TIMEOUT` |
| sources | `remote_m3u` | 主远程 TXT 源 | `REMOTE_M3U` |
| sources | `remote_m3u2` | 第二源，留空关闭 | `REMOTE_M3U2` |
| auth | `admin_password` | 后台登录密码，**必填** | `ADMIN_PASSWORD` / `IPTV_ADMIN_PASSWORD` |
| playback | `valid_minutes` | 有效期（分钟），0=立即过期 | `VALID_MINUTES` |
| playback | `ad_url` | 过期后 `/play/` 跳转的广告地址 | `AD_URL` |
| playback | `enable_all_groups` | 1=全部开放，0=仅后台勾选 | `ENABLE_ALL_GROUPS` |

后台 `/admin` 保存的设置会写入 `data/config.txt`（优先级高于 `config.ini` 的 playback 段）。

> `config.ini` 不随仓库提交（已写入 `.gitignore`）。首次部署请复制 `config.example.ini` 为 `config.ini` 并填写 `admin_password`，或直接用环境变量 `ADMIN_PASSWORD`。

## 接口

| 路径 | 说明 |
|---|---|
| `GET /live.txt` | TXT 订阅（gzip + ETag + 304） |
| `GET /live.m3u` | M3U 订阅 |
| `GET /play/<id>.m3u8` | 302 跳转到上游真实地址；过期时跳广告 |
| `GET /health` | 健康检查 JSON |
| `GET /api/groups` | 分类列表 |
| `GET /info` | 订阅分类页 |
| `GET /token` | 订阅地址复制页 |
| `GET /` | 状态首页 |
| `GET/POST /login`、`GET/POST /admin` | 后台登录与管理 |

## 数据文件（`data/`）

`config.txt`（后台设置）、`groups.json`（分类列表）、`playmap.json`（序号→上游地址）、`channel_ids.json`（稳定递增序号）、`source1.cache` / `source2.cache`（远程源缓存）、`live.txt` / `live.m3u`（生成的订阅）。重启后会优先复用已有缓存。

## 行为说明

- 端口与密码全部由配置决定，无终端交互，适合后台运行
- 分类开放只受 `enable_all_groups` 与后台勾选控制
- 未配置 `base_url` / `public_host` 时使用本机局域网 IP；部署在 Render 时自动使用平台域名
- 启动时打印配置与源地址，运行期只在更新成功/出错时输出

## 安全提示

- `admin_password` 留空会直接拒绝启动
- 上游源地址是第三方 HTTP 地址，内容与可用性不受你控制，建议换成自己的源
- `/admin` 走明文 HTTP，公网部署请套 HTTPS 反代或限制来源 IP
