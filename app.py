#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPTV 订阅服务 · iptv-slim

功能：
  - 定时拉取两个远程 TXT 源，3 次重试，失败回退历史缓存
  - 生成 /live.txt、/live.m3u（gzip + ETag），稳定递增频道序号 /play/<id>.m3u8
  - 后台 /admin（密码登录）可调有效期、广告地址、分类开关
  - 所有密钥/密码/端口/源地址来自 config.ini（环境变量可覆盖）
  - 零第三方依赖，纯标准库
"""

from __future__ import annotations

import configparser
import gzip
import hashlib
import hmac
import http.cookies
import http.server
import json
import os
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo

    BJ_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover
    BJ_TZ = timezone(timedelta(hours=8))

ROOT = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "iptv-slim"


# ============================================================
# 配置加载：环境变量 > config.ini > 默认值
# ============================================================
_CONFIG_PATH = os.environ.get("CONFIG_FILE") or os.path.join(ROOT, "config.ini")
_CP = configparser.ConfigParser()
if os.path.isfile(_CONFIG_PATH):
    _CP.read(_CONFIG_PATH, encoding="utf-8")


def cfg(section: str, key: str, env_names: tuple[str, ...] = (), default: str = "") -> str:
    for name in env_names:
        if name in os.environ:
            return os.environ[name].strip()
    try:
        return _CP.get(section, key).strip()
    except Exception:
        return default


def _parse_port(value: str, source: str) -> int:
    try:
        port = int(str(value).strip())
    except ValueError:
        raise SystemExit(f"{source} 不是有效端口：{value}")
    if not 1 <= port <= 65535:
        raise SystemExit(f"{source} 端口超出有效范围：{port}")
    return port


def get_local_ip() -> str:
    """当前设备用于局域网访问的 IPv4 地址。"""
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and ip != "127.0.0.1":
            return ip
    except Exception:
        pass
    finally:
        if sock:
            try:
                sock.close()
            except Exception:
                pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass
    return "127.0.0.1"


PORT = _parse_port(
    cfg("server", "port", ("PORT", "SERVER_PORT", "LOCAL_PORT"), "10000"),
    "配置项 server.port / 环境变量 PORT",
)
_MANUAL_BASE = cfg("server", "base_url", ("BASE_URL",), "").rstrip("/")
_MANUAL_HOST = cfg("server", "public_host", ("PUBLIC_HOST", "SERVER_IP"), "")
PUBLIC_HOST = _MANUAL_HOST
# 云平台自动注入的对外地址（Render 等），免去手填 BASE_URL
BASE_URL = _MANUAL_BASE or (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
# 未显式配置对外地址时，使用首次请求的 Host 头作为 BASE_URL
_AUTO_BASE_URL = not (BASE_URL or PUBLIC_HOST)
if not BASE_URL:
    PUBLIC_HOST = PUBLIC_HOST or get_local_ip()
    BASE_URL = f"http://{PUBLIC_HOST}:{PORT}"
else:
    PUBLIC_HOST = urllib.parse.urlsplit(BASE_URL).hostname or PUBLIC_HOST or get_local_ip()

_DATA_DIR_CFG = cfg("server", "data_dir", ("DATA_DIR",), "data")
DATA_DIR = _DATA_DIR_CFG if os.path.isabs(_DATA_DIR_CFG) else os.path.join(ROOT, _DATA_DIR_CFG)
os.makedirs(DATA_DIR, exist_ok=True)

REFRESH_SECONDS = int(cfg("server", "refresh_seconds", ("REFRESH_SECONDS",), "120"))
FETCH_TIMEOUT = int(cfg("server", "fetch_timeout", ("FETCH_TIMEOUT",), "30"))

REMOTE_M3U = cfg("sources", "remote_m3u", ("REMOTE_M3U",), "")
REMOTE_M3U2 = cfg("sources", "remote_m3u2", ("REMOTE_M3U2",), "")

ADMIN_PASSWORD = cfg("auth", "admin_password", ("ADMIN_PASSWORD", "IPTV_ADMIN_PASSWORD"), "")
if not ADMIN_PASSWORD:
    raise SystemExit("未设置后台密码：请在 config.ini 的 [auth] admin_password 填写，或设置环境变量 ADMIN_PASSWORD。")

_VALID_MINUTES = int(cfg("playback", "valid_minutes", ("VALID_MINUTES",), "40000"))
_AD_URL = cfg("playback", "ad_url", ("AD_URL",), "")
_ENABLE_ALL_GROUPS = cfg("playback", "enable_all_groups", ("ENABLE_ALL_GROUPS",), "1") not in ("0", "false", "no")

F_CONFIG = os.path.join(DATA_DIR, "config.txt")
F_GROUPS = os.path.join(DATA_DIR, "groups.json")
F_PLAYMAP = os.path.join(DATA_DIR, "playmap.json")
F_CHANNEL_IDS = os.path.join(DATA_DIR, "channel_ids.json")
F_SOURCE1 = os.path.join(DATA_DIR, "source1.cache")
F_SOURCE2 = os.path.join(DATA_DIR, "source2.cache")
F_LIVE_TXT = os.path.join(DATA_DIR, "live.txt")
F_LIVE_M3U = os.path.join(DATA_DIR, "live.m3u")


def log(msg: str) -> None:
    prefixes = ("[GET异常]", "[POST异常]", "[远程更新异常]", "[JSON保存失败]", "[远程读取失败]")
    if msg.startswith("READY — ") or msg.startswith(prefixes):
        print(f"[{datetime.now(BJ_TZ).strftime('%H:%M:%S')}] {msg}", flush=True)


def bj_date() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d")


def atomic_write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def write_text(path: str, text: str) -> None:
    atomic_write(path, text.encode("utf-8"))


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def read_json(path: str, fallback: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return fallback


def write_json(path: str, obj: Any) -> None:
    try:
        atomic_write(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    except OSError as exc:
        log(f"[JSON保存失败] {path}: {exc}")


def html_escape(s: Any) -> str:
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#039;")
    )


def prepare_gzip(data: str) -> bytes:
    try:
        return gzip.compress(data.encode("utf-8"), mtime=0)
    except Exception:
        return b""


def http_get(url: str, timeout: int = FETCH_TIMEOUT) -> bytes | None:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = resp.read()
            return data or None
    except Exception as exc:
        log(f"[远程读取失败] {url}: {exc}")
        return None


# ============================================================
# 全局状态
# ============================================================
class State:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.valid_minutes = _VALID_MINUTES
        self.ad_url = _AD_URL
        self.start_time = int(time.time())
        self.enable_all_groups = _ENABLE_ALL_GROUPS
        self.enabled_groups: set[str] = set()
        self.all_groups: list[str] = []
        self.play_map: dict[str, str] = {}
        self.channel_ids: dict[str, Any] = {"next_id": 1, "url_to_id": {}}
        self.source1_cache = ""
        self.source2_cache = ""
        self.cached_txt = ""
        self.cached_m3u = ""
        self.cached_txt_gzip = b""
        self.cached_m3u_gzip = b""
        self.cached_txt_etag = ""
        self.cached_m3u_etag = ""
        self.cached_updated = time.time()
        self.cache_ready = False
        self.ip_map: dict[str, str] = {}
        self.date = bj_date()
        self.today = 0
        self.yesterday = 0
        self.sessions: set[str] = set()
        self.load_all()

    def load_all(self) -> None:
        self.load_config()
        groups = read_json(F_GROUPS, [])
        if isinstance(groups, list):
            self.all_groups = [str(g) for g in groups]
        pm = read_json(F_PLAYMAP, {})
        if isinstance(pm, dict):
            self.play_map = {str(k): str(v) for k, v in pm.items()}
        self.load_channel_ids()
        s1 = read_text(F_SOURCE1)
        s2 = read_text(F_SOURCE2)
        if s1:
            self.source1_cache = s1
        if s2:
            self.source2_cache = s2
        txt = read_text(F_LIVE_TXT)
        m3u = read_text(F_LIVE_M3U)
        if txt and m3u:
            self.set_subscription_cache(txt, m3u)

    def load_config(self) -> None:
        text = read_text(F_CONFIG)
        if text:
            for raw in text.splitlines():
                line = raw.strip()
                if line.startswith("minutes="):
                    try:
                        self.valid_minutes = int(line.split("=", 1)[1])
                    except ValueError:
                        pass
                elif line.startswith("ad="):
                    self.ad_url = line.split("=", 1)[1]
                elif line.startswith("start="):
                    try:
                        self.start_time = int(line.split("=", 1)[1])
                    except ValueError:
                        pass
                elif line.startswith("allgroups="):
                    self.enable_all_groups = line.split("=", 1)[1] == "1"
                elif line.startswith("groups="):
                    self.enabled_groups = {
                        g.strip() for g in line.split("=", 1)[1].split("|") if g.strip()
                    }
        if not self.start_time:
            self.start_time = int(time.time())

    def save_config(self) -> None:
        with self.lock:
            lines = [
                f"minutes={self.valid_minutes}",
                f"ad={self.ad_url}",
                f"start={self.start_time}",
                f"allgroups={1 if self.enable_all_groups else 0}",
                "groups=" + "|".join(sorted(self.enabled_groups)),
            ]
        write_text(F_CONFIG, "\n".join(lines) + "\n")

    def load_channel_ids(self) -> None:
        state = read_json(F_CHANNEL_IDS, None)
        if (
            isinstance(state, dict)
            and isinstance(state.get("next_id"), int)
            and state["next_id"] > 0
            and isinstance(state.get("url_to_id"), dict)
        ):
            self.channel_ids = state
            return
        ids: dict[str, Any] = {"next_id": 1, "url_to_id": {}}
        for id_text, url in self.play_map.items():
            try:
                num = int(id_text)
            except ValueError:
                continue
            if num > 0 and url:
                ids["url_to_id"][url] = num
                ids["next_id"] = max(ids["next_id"], num + 1)
        self.channel_ids = ids
        write_json(F_CHANNEL_IDS, ids)

    def set_subscription_cache(self, txt: str, m3u: str) -> None:
        with self.lock:
            self.cached_txt = txt
            self.cached_m3u = m3u
            self.cached_txt_gzip = prepare_gzip(txt)
            self.cached_m3u_gzip = prepare_gzip(m3u)
            self.cached_txt_etag = '"' + hashlib.sha256(txt.encode("utf-8")).hexdigest() + '"'
            self.cached_m3u_etag = '"' + hashlib.sha256(m3u.encode("utf-8")).hexdigest() + '"'
            self.cached_updated = time.time()
            self.cache_ready = True

    def expired(self) -> bool:
        with self.lock:
            return self.valid_minutes <= 0 or self.start_time == 0 or (
                time.time() > self.start_time + self.valid_minutes * 60
            )

    def count_visit(self, ip: str) -> None:
        with self.lock:
            d = bj_date()
            if self.date != d:
                self.yesterday = self.today
                self.today = 0
                self.ip_map = {}
                self.date = d
            if self.ip_map.get(ip) == d:
                return
            self.ip_map[ip] = d
            self.today += 1

    def is_group_enabled(self, group: str) -> bool:
        with self.lock:
            return self.enable_all_groups or group in self.enabled_groups


STATE = State()


# ============================================================
# 远程源更新线程
# ============================================================
def fetch_with_retry(url: str, label: str) -> bytes | None:
    for retry in range(1, 4):
        data = http_get(url)
        if data:
            log(f"{label}读取成功，第 {retry} 次")
            return data
        log(f"{label}读取失败，第 {retry} 次")
        if retry < 3:
            time.sleep(2)
    return None


def update_loop() -> None:
    client_remote = REMOTE_M3U
    client_remote2 = REMOTE_M3U2
    while True:
        try:
            all_lines: list[str] = []
            data1 = fetch_with_retry(client_remote, "主远程源") if client_remote else None
            if data1:
                STATE.source1_cache = data1.decode("utf-8", errors="replace")
                try:
                    atomic_write(F_SOURCE1, data1)
                except OSError as exc:
                    log(f"[远程更新异常] 主远程源缓存保存失败：{exc}")
            if STATE.source1_cache:
                all_lines.extend(STATE.source1_cache.split("\n"))
                all_lines.append("")
            if client_remote2:
                data2 = fetch_with_retry(client_remote2, "第二远程源")
                if data2:
                    STATE.source2_cache = data2.decode("utf-8", errors="replace")
                    try:
                        atomic_write(F_SOURCE2, data2)
                    except OSError as exc:
                        log(f"[远程更新异常] 第二远程源缓存保存失败：{exc}")
                if STATE.source2_cache:
                    all_lines.extend(STATE.source2_cache.split("\n"))
                    all_lines.append("")
            if not all_lines:
                time.sleep(REFRESH_SECONDS)
                continue
            txt_lines: list[str] = []
            m3u_lines: list[str] = ["#EXTM3U"]
            new_groups: list[str] = []
            group_seen: set[str] = set()
            new_play_map: dict[str, str] = {}
            new_url_to_id: dict[str, int] = {}
            with STATE.lock:
                working_ids = {
                    "next_id": max(1, int(STATE.channel_ids.get("next_id") or 1)),
                    "url_to_id": dict(STATE.channel_ids.get("url_to_id") or {}),
                }
            group = ""
            group_enabled = False
            for raw in all_lines:
                line = raw.strip()
                if not line:
                    continue
                if line.endswith(",#genre#"):
                    group = line[: -len(",#genre#")].strip()
                    if group and group not in group_seen:
                        group_seen.add(group)
                        new_groups.append(group)
                    group_enabled = STATE.is_group_enabled(group)
                    if group_enabled:
                        txt_lines.append(group + ",#genre#")
                    continue
                parts = line.split(",")
                if len(parts) < 2:
                    continue
                name = parts[0].strip()
                url = parts[-1].strip()
                if not name or not url:
                    continue
                pid_no = working_ids["url_to_id"].get(url)
                if pid_no is None:
                    pid_no = working_ids["next_id"]
                    working_ids["next_id"] += 1
                new_url_to_id[url] = pid_no
                if not group_enabled:
                    continue
                pid = str(pid_no)
                new_play_map[pid] = url
                fake = BASE_URL + "/play/" + pid + ".m3u8"
                txt_lines.append(name + "," + fake)
                m3u_lines.append(f'#EXTINF:-1 group-title="{group}",' + name)
                m3u_lines.append(fake)
            if new_groups:
                with STATE.lock:
                    STATE.all_groups = new_groups
                write_json(F_GROUPS, new_groups)
            new_txt = "\n".join(txt_lines)
            new_m3u = "\n".join(m3u_lines)
            if txt_lines and new_txt:
                atomic_write(F_LIVE_TXT, new_txt.encode("utf-8"))
                atomic_write(F_LIVE_M3U, new_m3u.encode("utf-8"))
                STATE.set_subscription_cache(new_txt, new_m3u)
                with STATE.lock:
                    STATE.play_map = new_play_map
                write_json(F_PLAYMAP, new_play_map)
                if new_url_to_id:
                    write_json(
                        F_CHANNEL_IDS,
                        {"next_id": working_ids["next_id"], "url_to_id": new_url_to_id},
                    )
                log("READY — 订阅已更新：" + BASE_URL + "/live.m3u")
        except Exception as exc:
            log(f"[远程更新异常] {exc}")
        time.sleep(REFRESH_SECONDS)


# ============================================================
# HTML 片段
# ============================================================
LOGIN_HTML = """<!DOCTYPE html>
<html><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;font-family:Arial;background:linear-gradient(135deg,#0f2027,#203a43,#2c5364);color:#fff}
.card{width:90%;max-width:380px;padding:35px 25px;border-radius:22px;background:rgba(0,0,0,.45);box-shadow:0 10px 40px rgba(0,0,0,.5);text-align:center}
input,button{width:100%;padding:14px;border:none;border-radius:10px;font-size:16px;margin:10px 0}
button{background:#00d4ff}
</style>
<div class="card"><h2>IPTV 管理后台</h2>
<form method="post"><input type="password" name="password" placeholder="请输入后台密码" required><button>登录后台</button></form>
</div></html>"""


# ============================================================
# HTTP 服务
# ============================================================
class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "IPTV-Slim/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def respond(
        self,
        status: int,
        body: bytes | str = b"",
        content_type: str = "text/plain; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if isinstance(body, str):
            body = body.encode("utf-8")
        reason = self.responses.get(status, ("OK",))[0]
        self.send_response(status, reason)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for key, val in (extra_headers or {}).items():
            self.send_header(key, val)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def redirect(self, url: str) -> None:
        self.respond(302, b"", "text/plain; charset=utf-8", {"Location": url})

    def cookies(self) -> dict[str, str]:
        raw = self.headers.get("Cookie", "")
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return {}
        return {k: m.value for k, m in jar.items()}

    def form_lists(self) -> dict[str, list[str]]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(min(length, 1024 * 1024)) if length > 0 else b""
        try:
            return urllib.parse.parse_qs(
                raw.decode("utf-8", errors="replace"), keep_blank_values=True
            )
        except Exception:
            return {}

    def form(self) -> dict[str, str]:
        return {k: v[0] for k, v in self.form_lists().items() if v}

    def client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def is_login(self) -> bool:
        token = self.cookies().get("iptv_admin", "")
        with STATE.lock:
            return bool(token and token in STATE.sessions)

    def _sync_base_url(self) -> None:
        """未手动配置对外地址时，按首次请求的 Host 头自动确定 BASE_URL。"""
        global BASE_URL, PUBLIC_HOST, _AUTO_BASE_URL
        if not _AUTO_BASE_URL:
            return
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return
        proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip() or "http"
        candidate = f"{proto}://{host}"
        BASE_URL = candidate
        PUBLIC_HOST = urllib.parse.urlsplit(candidate).hostname or host
        _AUTO_BASE_URL = False

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        try:
            self._sync_base_url()
            self._route_get()
        except Exception as exc:
            log(f"[GET异常] {self.path}: {exc}")
            self.respond(500, "internal error")

    def do_POST(self) -> None:
        try:
            self._sync_base_url()
            self._route_post()
        except Exception as exc:
            log(f"[POST异常] {self.path}: {exc}")
            self.respond(500, "internal error")

    # ---------------- GET 路由 ----------------
    def _route_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/health":
            with STATE.lock:
                data = {
                    "ok": True, "app": APP_NAME, "host": PUBLIC_HOST, "port": PORT,
                    "base_url": BASE_URL, "date": bj_date(),
                    "groups": len(STATE.all_groups), "channels": len(STATE.play_map),
                    "cache_ready": STATE.cache_ready,
                }
            return self.respond(200, json.dumps(data, ensure_ascii=False), "application/json; charset=utf-8")
        if path.startswith("/play/"):
            return self.play(path)
        if path in ("/live.txt", "/live.m3u"):
            return self.serve_subscription(path)
        if path == "/api/groups":
            with STATE.lock:
                groups = list(STATE.all_groups)
            return self.respond(
                200,
                json.dumps({"date": bj_date(), "groups": groups}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/info":
            return self.respond(200, self.info_html(), "text/html; charset=utf-8")
        if path == "/token":
            return self.respond(200, self.token_html(), "text/html; charset=utf-8")
        if path == "/login":
            return self.respond(200, LOGIN_HTML, "text/html; charset=utf-8")
        if path == "/admin":
            if not self.is_login():
                return self.redirect("/login")
            return self.respond(200, self.admin_html(), "text/html; charset=utf-8")
        if path == "/":
            return self.respond(200, self.index_html(), "text/html; charset=utf-8")
        return self.respond(404, "404 Not Found", "text/plain; charset=utf-8")

    # ---------------- POST 路由 ----------------
    def _route_post(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/login":
            form = self.form()
            if hmac.compare_digest(form.get("password", ""), ADMIN_PASSWORD):
                token = secrets.token_hex(32)
                with STATE.lock:
                    STATE.sessions.add(token)
                self.send_response(302)
                self.send_header("Location", "/admin")
                self.send_header("Set-Cookie", f"iptv_admin={token}; Path=/; Max-Age=604800; HttpOnly")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            return self.respond(200, LOGIN_HTML, "text/html; charset=utf-8")
        if path == "/admin":
            if not self.is_login():
                return self.redirect("/login")
            form = self.form_lists()
            with STATE.lock:
                if form.get("minutes", [""])[0] != "":
                    try:
                        STATE.valid_minutes = int(form["minutes"][0])
                    except ValueError:
                        pass
                STATE.ad_url = form.get("ad", [STATE.ad_url])[0]
                STATE.enable_all_groups = form.get("allgroups", [""])[0] == "1"
                STATE.enabled_groups = set(form.get("groups", []))
                if form.get("resettime", [""])[0] == "1":
                    STATE.start_time = int(time.time())
                STATE.save_config()
            return self.redirect("/admin")
        return self.respond(404, "404 Not Found")

    # ---------------- 业务 ----------------
    def play(self, path: str) -> None:
        if STATE.expired():
            with STATE.lock:
                ad = STATE.ad_url
            return self.redirect(ad)
        pid = path[len("/play/"):]
        if pid.endswith(".m3u8"):
            pid = pid[:-5]
        with STATE.lock:
            url = STATE.play_map.get(pid)
        if not url:
            return self.respond(404, "404 Not Found")
        STATE.count_visit(self.client_ip())
        return self.redirect(url)

    def serve_subscription(self, path: str) -> None:
        STATE.count_visit(self.client_ip())
        with STATE.lock:
            if not STATE.cache_ready:
                return self.respond(503, "订阅缓存正在初始化", "text/plain; charset=utf-8")
            if path == "/live.txt":
                data, zipped, etag, updated = (
                    STATE.cached_txt, STATE.cached_txt_gzip, STATE.cached_txt_etag, STATE.cached_updated
                )
                ctype = "text/plain; charset=utf-8"
            else:
                data, zipped, etag, updated = (
                    STATE.cached_m3u, STATE.cached_m3u_gzip, STATE.cached_m3u_etag, STATE.cached_updated
                )
                ctype = "application/vnd.apple.mpegurl"
        headers = {
            "ETag": etag,
            "Last-Modified": time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(updated)),
            "Cache-Control": "public, max-age=60, must-revalidate",
            "Vary": "Accept-Encoding",
        }
        inm = self.headers.get("If-None-Match", "")
        if inm:
            for cand in inm.split(","):
                cand = cand.strip()
                if cand == "*" or cand == etag:
                    return self.respond(304, b"", ctype, headers)
        else:
            ims = self.headers.get("If-Modified-Since", "")
            if ims:
                try:
                    import email.utils
                    since = email.utils.parsedate_to_datetime(ims).timestamp()
                    if int(updated) <= int(since):
                        return self.respond(304, b"", ctype, headers)
                except Exception:
                    pass
        if "gzip" in self.headers.get("Accept-Encoding", "") and zipped:
            headers["Content-Encoding"] = "gzip"
            return self.respond(200, zipped, ctype, headers)
        return self.respond(200, data, ctype, headers)

    def info_html(self) -> str:
        with STATE.lock:
            groups = list(STATE.all_groups)
        open_html = "".join(
            f'<span class="tag">{html_escape(g)}</span>' for g in groups if STATE.is_group_enabled(g)
        ) or '<div class="empty">暂无开放分类</div>'
        all_html = "".join(f'<span class="tag">{html_escape(g)}</span>' for g in groups) or '<div class="empty">暂无分类数据</div>'
        return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>订阅分类</title><style>
*{{box-sizing:border-box}}body{{margin:0;padding:25px 15px;font-family:Arial,"Microsoft YaHei",sans-serif;background:linear-gradient(135deg,#000428,#004e92);color:#fff;min-height:100vh}}
.card{{width:100%;max-width:700px;margin:auto;background:rgba(0,0,0,.65);padding:25px;border-radius:20px;box-shadow:0 0 25px rgba(0,255,255,.3)}}
h2{{text-align:center;color:#00ffff}}.section{{background:#111;border-radius:15px;padding:18px;margin-top:18px}}
.title{{font-size:18px;color:#00ffff;margin-bottom:15px}}.tags{{display:flex;flex-wrap:wrap;gap:9px}}
.tag{{background:#1d1d1d;border-radius:8px;padding:9px 12px;font-size:14px}}.empty{{color:#888}}
.footer{{text-align:center;color:#777;font-size:12px;margin-top:25px}}</style></head><body><div class="card">
<h2>订阅分类</h2><div class="section"><div class="title">已开放内容</div><div class="tags">{open_html}</div></div>
<div class="section"><div class="title">全部内容预览</div><div class="tags">{all_html}</div></div>
<div class="footer">订阅地址：{html_escape(BASE_URL)}/live.txt</div></div></body></html>"""

    def token_html(self) -> str:
        txt_url = BASE_URL + "/live.txt"
        m3u_url = BASE_URL + "/live.m3u"
        return f"""<!DOCTYPE html><html><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{{background:#000;color:#0ff;font-family:sans-serif;text-align:center;padding-top:60px}}
.box{{background:#111;padding:30px;border-radius:20px;width:90%;max-width:460px;margin:auto}}
.url{{filter:blur(8px);background:#000;padding:10px;margin:10px;border-radius:8px;word-break:break-all}}
button{{padding:10px 20px;background:#0ff;border:none;border-radius:8px;margin:6px}}</style>
<div class="box"><h2>IPTV 订阅</h2><div class="url">{html_escape(txt_url)}</div>
<button onclick="copy('{txt_url}')">复制TXT</button><div class="url">{html_escape(m3u_url)}</div>
<button onclick="copy('{m3u_url}')">复制M3U</button></div>
<script>function copy(t){{navigator.clipboard.writeText(t).then(()=>alert("复制成功"));}}</script></html>"""

    def admin_html(self) -> str:
        with STATE.lock:
            groups = list(STATE.all_groups)
            today, yesterday, valid_minutes, ad_url, start_time, all_open, enabled = (
                STATE.today, STATE.yesterday, STATE.valid_minutes, STATE.ad_url,
                STATE.start_time, STATE.enable_all_groups, set(STATE.enabled_groups),
            )
        remain = max(0, int(start_time + valid_minutes * 60 - time.time())) if valid_minutes > 0 else 0
        group_html = ""
        for g in groups:
            checked = "checked" if g in enabled else ""
            group_html += (
                f'<label class="group"><input type="checkbox" name="groups" value="{html_escape(g)}" {checked}>'
                f'<span>{html_escape(g)}</span></label>'
            )
        all_checked = "checked" if all_open else ""
        return f"""<!DOCTYPE html><html><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{{box-sizing:border-box}}body{{margin:0;padding:30px 15px;font-family:Arial,"Microsoft YaHei",sans-serif;background:linear-gradient(135deg,#000428,#004e92);color:#fff}}
.card{{background:rgba(0,0,0,.65);padding:25px;border-radius:20px;width:100%;max-width:750px;margin:auto}}
h2{{text-align:center;color:#00ffff}}.stats{{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}}
.stat{{background:#111;border-radius:12px;padding:15px;text-align:center}}.stat b{{display:block;font-size:22px;color:#00ffff;margin-top:8px}}
.section{{margin-top:20px;padding:18px;background:#111;border-radius:14px}}
.groups{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-top:15px}}
.group{{background:#1a1a1a;padding:12px;border-radius:10px;display:flex;align-items:center;gap:8px}}
input[type=text],input[type=number]{{width:100%;padding:12px;margin:8px 0 15px;border:none;border-radius:8px}}
button{{width:100%;padding:14px;margin-top:20px;border:none;border-radius:10px;background:#00d4ff;font-size:16px;font-weight:bold}}
.tip{{font-size:13px;color:#aaa;line-height:1.7}}
</style><body><div class="card"><h2>IPTV 订阅管理</h2>
<div class="stats"><div class="stat">昨日访问<b>{yesterday}</b></div><div class="stat">今日访问<b>{today}</b></div>
<div class="stat">剩余时间<b>{remain}秒</b></div></div>
<form method="post"><div class="section"><b>有效时间设置</b>
<p>有效时间（分钟）</p><input type="number" name="minutes" value="{valid_minutes}">
<p>广告地址</p><input type="text" name="ad" value="{html_escape(ad_url)}">
<label><input type="checkbox" name="resettime" value="1"> 保存时重新开始计时</label></div>
<div class="section"><b>频道分类开放设置</b><p class="tip">勾选为手动开放；勾选“全部开放”则忽略下面勾选。</p>
<label><input type="checkbox" id="allgroups" name="allgroups" value="1" {all_checked}> 全部开放所有频道</label>
<div class="groups">{group_html}</div><button type="submit">保存设置</button></div></form>
<a href="/" style="color:#00ffff">服务状态</a></div>
<script>const allBox=document.querySelector('#allgroups');const groups=document.querySelectorAll('input[name="groups"]');
function updateGroups(){{groups.forEach(x=>x.disabled=allBox.checked);}}
allBox.addEventListener('change',updateGroups);updateGroups();</script></body></html>"""

    def index_html(self) -> str:
        with STATE.lock:
            groups = list(STATE.all_groups)
            cache_count = len(groups)
            channels = len(STATE.play_map)
            today, yesterday = STATE.today, STATE.yesterday
            ready = STATE.cache_ready
        tags = "".join(
            f'<span class="tag">{html_escape(g)}</span>' for g in groups if STATE.is_group_enabled(g)
        ) or '<span class="small">暂无开放分类</span>'
        return f"""<!DOCTYPE html><html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>IPTV 订阅服务</title><style>
*{{box-sizing:border-box}}body{{margin:0;padding:25px 15px;font-family:Arial,"Microsoft YaHei",sans-serif;background:linear-gradient(135deg,#000428,#004e92);color:#fff}}
.card{{max-width:850px;margin:auto;background:rgba(0,0,0,.65);padding:25px;border-radius:20px}}
h2{{text-align:center;color:#00ffff}}.box{{background:#111;padding:18px;border-radius:15px;margin-top:15px}}
.tag{{display:inline-block;background:#222;padding:8px 12px;border-radius:8px;margin:4px}}
.small{{color:#999;font-size:13px}}</style></head><body><div class="card"><h2>IPTV 订阅服务</h2>
<div class="box"><b style="color:#00ff99">● {'服务运行正常' if ready else '缓存初始化中'}</b><br><br>
<strong>订阅 TXT：</strong><a href="/live.txt" style="color:#00ffff">/live.txt</a><br>
<strong>订阅 M3U：</strong><a href="/live.m3u" style="color:#00ffff">/live.m3u</a><br>
<strong>今日访问：</strong>{today}　<strong>昨日访问：</strong>{yesterday}<br>
<strong>分类缓存：</strong>{cache_count} 个　<strong>频道：</strong>{channels} 个</div>
<div class="box"><strong>当前开放内容</strong><br><br>{tags}</div>
<div class="box small">管理后台：<a href="/admin" style="color:#00ffff">/admin</a>　单端口 {html_escape(BASE_URL)}</div>
</div></body></html>"""


class Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    print("=" * 62, flush=True)
    print("运行模式：IPTV 订阅服务", flush=True)
    print(f"配置文件：{_CONFIG_PATH}", flush=True)
    print(f"监听端口：{PORT}", flush=True)
    print(f"访问地址：{BASE_URL}", flush=True)
    print(f"订阅链接：{BASE_URL}/live.m3u", flush=True)
    print(f"管理后台：{BASE_URL}/admin", flush=True)
    print(f"主远程源：{REMOTE_M3U or '（未配置）'}", flush=True)
    print(f"第二远程源：{REMOTE_M3U2 or '（关闭）'}", flush=True)
    print("按 Ctrl+C 可以停止服务。", flush=True)
    print("=" * 62, flush=True)
    threading.Thread(target=update_loop, daemon=True, name="iptv-update").start()
    try:
        srv = Server(("0.0.0.0", PORT), Handler)
    except OSError as exc:
        print(f"启动失败：无法监听端口 {PORT}。原因：{exc}", flush=True)
        return
    log(f"READY — 订阅地址1：{BASE_URL}/live.txt")
    log(f"READY — 订阅地址2：{BASE_URL}/live.m3u")
    log(f"READY — 管理后台：{BASE_URL}/admin")
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("正在停止服务……", flush=True)
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
