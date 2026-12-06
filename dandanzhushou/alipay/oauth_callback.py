# -*- coding: utf-8 -*-
"""本地授权回调服务：自动接收支付宝返回的 auth_code。

一键接入的做法：
1. 在本机回环地址监听 redirect_uri（默认 127.0.0.1:8765/alipay/callback）；
2. 打开浏览器让用户登录并同意授权；
3. 支付宝跳回本机时，服务直接从查询串里取 auth_code，页面提示「可关闭」；
4. 主线程等待这个 code，再换令牌，用户不需要复制粘贴任何东西。

安全约束：只监听回环地址，只接受与配置完全一致的路径，state 由调用方校验。
"""
from __future__ import annotations

import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from dandanzhushou.alipay.client import AlipayError

_LOOPBACK = {"127.0.0.1", "localhost", "::1", ""}

_OK_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权成功</title>
<style>body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
background:#f3f4f6;color:#111827;display:flex;align-items:center;justify-content:center;
height:100vh;margin:0}.card{background:#fff;border:1px solid #e5e7eb;border-radius:16px;
padding:36px 44px;text-align:center;box-shadow:0 8px 24px rgba(0,0,0,.06)}
h1{font-size:20px;margin:0 0 10px;color:#1677ff}p{color:#6b7280;font-size:14px;margin:0}
</style></head><body><div class="card"><h1>授权成功</h1>
<p>请返回「蛋蛋助手」窗口，账单会自动加载，本页可直接关闭。</p></div></body></html>"""

_FAIL_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权未完成</title>
<style>body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
background:#f3f4f6;color:#111827;display:flex;align-items:center;justify-content:center;
height:100vh;margin:0}.card{background:#fff;border:1px solid #e5e7eb;border-radius:16px;
padding:36px 44px;text-align:center;box-shadow:0 8px 24px rgba(0,0,0,.06)}
h1{font-size:20px;margin:0 0 10px;color:#dc2626}p{color:#6b7280;font-size:14px;margin:0}
</style></head><body><div class="card"><h1>授权未完成</h1>
<p>没有收到授权码，请回到「蛋蛋助手」重试。</p></div></body></html>"""


class _Handler(BaseHTTPRequestHandler):
    server_version = "DandanZhushouOAuth/1.0"

    def do_GET(self) -> None:  # noqa: N802 - 标准库命名
        owner: OAuthCallbackServer | None = getattr(self.server, "owner", None)
        if owner is None:
            self._reply(404, _FAIL_PAGE)
            return
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path != owner.path:
            self._reply(404, _FAIL_PAGE)
            return
        query = urllib.parse.parse_qs(parsed.query)
        code = (query.get("auth_code") or [""])[0].strip()
        state = (query.get("state") or [""])[0].strip()
        if not code:
            owner._capture("", state)
            self._reply(200, _FAIL_PAGE)
            return
        owner._capture(code, state)
        self._reply(200, _OK_PAGE)

    def _reply(self, status: int, page: str) -> None:
        body = page.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:  # 不在控制台打印授权码
        return


class OAuthCallbackServer:
    """一次授权对应一个实例；start() 后调用 wait() 等待 auth_code。"""

    def __init__(self, redirect_uri: str) -> None:
        parts = urllib.parse.urlsplit(redirect_uri)
        host = (parts.hostname or "127.0.0.1").strip()
        if host not in _LOOPBACK:
            raise AlipayError("授权回调地址必须指向本机（127.0.0.1）")
        self.host = "127.0.0.1" if host in ("localhost", "::1", "") else host
        self.port = parts.port or 8765
        self.path = parts.path or "/"
        self._code = ""
        self._state = ""
        self._event = threading.Event()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """绑定端口并开始监听；端口被占用时抛 OSError。"""
        if self._httpd is not None:
            return
        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        except OSError as exc:
            raise OSError(
                f"无法监听 {self.host}:{self.port}（{exc}）。"
                "请关闭占用该端口的程序后重试。") from exc
        self._httpd.owner = self            # type: ignore[attr-defined]
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="alipay-oauth", daemon=True)
        self._thread.start()

    def _capture(self, code: str, state: str) -> None:
        self._code, self._state = code, state
        self._event.set()

    def wait(self, timeout: float = 120.0) -> tuple[str, str] | None:
        """等待授权回调；超时返回 None。"""
        if not self._event.wait(timeout):
            return None
        return self._code, self._state

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is None:
            return
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001 - 关闭失败不应影响界面
            pass
        httpd.server_close()
