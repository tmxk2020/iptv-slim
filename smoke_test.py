#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自测：本地起一个假上游源 + 启动 app.py，逐项校验接口。

用法：python3 smoke_test.py
不依赖外网，不改动 config.ini，测试数据写在 _verify_tmp/ 下，跑完自动清理。
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = os.path.join(HERE, "_verify_tmp")
MOCK_PORT = 18981
APP_PORT = 18980
ADMIN_PW = "test-pass-123"

MOCK_TXT = """央卫频道,#genre#
CCTV1,http://mock.example/cctv1.m3u8
CCTV2,http://mock.example/cctv2.m3u8
体育频道,#genre#
ESPN,http://mock.example/espn.m3u8
"""
MOCK_TXT2 = """体育频道,#genre#
广东体育,http://mock.example/gdty.m3u8
"""


class MockHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        body = MOCK_TXT if self.path == "/live.txt" else MOCK_TXT2
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def req(method, path, data=None, headers=None):
    """返回 (status, headers, body_text)。"""
    url = f"http://127.0.0.1:{APP_PORT}{path}"
    body = urllib.parse.urlencode(data, doseq=True).encode() if data is not None else None
    r = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    if body is not None:
        r.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        resp = OPENER.open(r, timeout=5)
        return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")


PASSED = []
FAILED = []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  ({detail})" if detail and not cond else ""))


def main():
    if os.path.isdir(TMP):
        shutil.rmtree(TMP)
    os.makedirs(TMP)
    cfg_path = os.path.join(TMP, "config.ini")
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(f"""[server]
port = {APP_PORT}
base_url = http://127.0.0.1:{APP_PORT}
data_dir = {os.path.join(TMP, 'data')}
refresh_seconds = 2
fetch_timeout = 5

[sources]
remote_m3u = http://127.0.0.1:{MOCK_PORT}/live.txt
remote_m3u2 = http://127.0.0.1:{MOCK_PORT}/txt

[auth]
admin_password = {ADMIN_PW}

[playback]
valid_minutes = 60
ad_url = http://ad.example/promo.mp4
enable_all_groups = 1
""")

    mock = http.server.ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockHandler)
    threading.Thread(target=mock.serve_forever, daemon=True).start()

    env = dict(os.environ)
    env["CONFIG_FILE"] = cfg_path
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "app.py")],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=env, text=True,
    )
    try:
        # 等待缓存就绪
        ready = False
        for _ in range(60):
            try:
                st, _, body = req("GET", "/health")
                if st == 200 and json.loads(body).get("cache_ready"):
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        check("启动并完成首轮远程源拉取", ready)
        if not ready:
            return

        st, _, body = req("GET", "/health")
        info = json.loads(body)
        check("/health 返回服务标识", info["app"] == "iptv-slim", body)
        check("/health 统计分类=2 频道=4", info["groups"] == 2 and info["channels"] == 4, body)

        st, _, body = req("GET", "/live.txt")
        check("/live.txt 200", st == 200)
        check("/live.txt 含分类与转发地址", "央卫频道,#genre#" in body and "/play/" in body, body[:200])
        check("/live.txt 两个源都合并", "CCTV1" in body and "ESPN" in body and "广东体育" in body, body[:300])

        st, _, body = req("GET", "/live.m3u")
        check("/live.m3u 200 且为 m3u", st == 200 and body.startswith("#EXTM3U") and "#EXTINF" in body)

        # ETag / 304
        st, hdrs, _ = req("GET", "/live.txt")
        etag = hdrs.get("ETag")
        st304, _, _ = req("GET", "/live.txt", headers={"If-None-Match": etag})
        check("/live.txt 支持 ETag 304", st304 == 304, f"etag={etag} st={st304}")

        # gzip
        r = urllib.request.Request(f"http://127.0.0.1:{APP_PORT}/live.txt", headers={"Accept-Encoding": "gzip"})
        resp = OPENER.open(r, timeout=5)
        raw = resp.read()
        check("/live.txt 支持 gzip", resp.headers.get("Content-Encoding") == "gzip" and raw[:2] == b"\x1f\x8b")

        # /play/ 跳转
        st, hdrs, _ = req("GET", "/play/1.m3u8")
        check("/play/1.m3u8 302 到上游地址", st == 302 and hdrs.get("Location", "").startswith("http://mock.example/"), str(hdrs.get("Location")))
        st, _, _ = req("GET", "/play/99999.m3u8")
        check("/play/未知序号 404", st == 404)

        # 页面
        for path in ("/", "/info", "/token", "/api/groups"):
            st, _, body = req("GET", path)
            check(f"GET {path} 200", st == 200, str(st))
        st, _, body = req("GET", "/api/groups")
        check("/api/groups 返回分类", set(json.loads(body)["groups"]) == {"央卫频道", "体育频道"}, body)

        # 后台鉴权
        st, hdrs, _ = req("GET", "/admin")
        check("未登录访问 /admin 跳 /login", st == 302 and hdrs.get("Location") == "/login", f"{st} {hdrs.get('Location')}")
        st, _, body = req("POST", "/login", {"password": "123456"})
        check("默认弱密码 123456 登录失败", st == 200 and "Set-Cookie" not in body)
        st, hdrs, _ = req("POST", "/login", {"password": ADMIN_PW})
        cookie = hdrs.get("Set-Cookie", "")
        check("config.ini 中的密码登录成功", st == 302 and "iptv_admin=" in cookie, f"{st} {cookie}")
        ck = {"Cookie": cookie.split(";")[0]}

        st, _, body = req("GET", "/admin", headers=ck)
        check("登录后 /admin 200 且含分类", st == 200 and "央卫频道" in body)

        # 后台保存：关闭全开放 + 只勾选央卫频道
        st, hdrs, _ = req("POST", "/admin", {"minutes": "30", "ad": "http://ad.example/x.mp4", "groups": ["央卫频道"], "resettime": "1"}, headers=ck)
        check("POST /admin 保存后 302", st == 302)
        cfg_txt = open(os.path.join(TMP, "data", "config.txt"), encoding="utf-8").read()
        check("后台设置落盘到 data/config.txt", "minutes=30" in cfg_txt and "allgroups=0" in cfg_txt and "groups=央卫频道" in cfg_txt, cfg_txt)

        time.sleep(3.0)  # 等一轮刷新（refresh_seconds=2）
        st, _, body = req("GET", "/live.txt")
        check("分类开关生效：仅央卫频道", "央卫频道" in body and "ESPN" not in body and "广东体育" not in body, body[:300])

        # 过期后跳广告
        req("POST", "/admin", {"minutes": "0", "ad": "http://ad.example/x.mp4", "allgroups": "1"}, headers=ck)
        st, hdrs, _ = req("GET", "/play/1.m3u8")
        check("有效期 0 时 /play/ 跳广告", st == 302 and hdrs.get("Location") == "http://ad.example/x.mp4", f"{st} {hdrs.get('Location')}")


    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        mock.shutdown()
        mock.server_close()
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n结果：{len(PASSED)} 项通过，{len(FAILED)} 项失败")
    if FAILED:
        print("失败项：" + ", ".join(FAILED))
        sys.exit(1)


if __name__ == "__main__":
    main()
