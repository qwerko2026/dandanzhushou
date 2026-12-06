# -*- coding: utf-8 -*-
"""内置网络加速（net_boost）回归测试。

覆盖：本地代理的 HTTP 转发、CONNECT 隧道、解析优选与缓存、
以及网页层「失败自动重试 + 写法变体」的行为。
"""
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from dandanzhushou.core.automation import net_boost
from dandanzhushou.core.automation.net_boost import SmartProxy, _Resolver


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b"PROXIED_OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: D102
        pass


@pytest.fixture()
def origin():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest.fixture()
def proxy():
    p = SmartProxy()
    p.start()
    yield p
    p.stop()


def _read_all(sock):
    data = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            return data
        data += chunk


def test_proxy_http_forwarding(origin, proxy):
    """绝对 URI 形式的 HTTP 请求经代理转发后内容一致。"""
    port = origin.server_port
    sock = socket.create_connection((proxy._bind, proxy.port), timeout=5)
    try:
        sock.sendall(
            f"GET http://127.0.0.1:{port}/hello HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n\r\n".encode())
        data = _read_all(sock)
    finally:
        sock.close()
    assert b"200" in data.split(b"\r\n")[0]
    assert b"PROXIED_OK" in data
    assert proxy.stats["http"] == 1


def test_proxy_connect_tunnel(origin, proxy):
    """HTTPS 用的 CONNECT 隧道：握手后原始字节双向透传。"""
    port = origin.server_port
    sock = socket.create_connection((proxy._bind, proxy.port), timeout=5)
    try:
        sock.sendall(
            f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(1024)
        assert b"200" in head.split(b"\r\n")[0]
        sock.sendall(
            f"GET /tunnel HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            f"Connection: close\r\n\r\n".encode())
        data = _read_all(sock)
    finally:
        sock.close()
    assert b"PROXIED_OK" in data
    assert proxy.stats["connect"] == 1


def test_proxy_uses_resolved_ip_not_hostname(origin, proxy, monkeypatch):
    """非直连域名要走「解析 → 选 IP → 连接」，且能命中备用线路。"""
    monkeypatch.setattr(net_boost, "_is_bypass", lambda host: False)
    monkeypatch.setattr(net_boost, "_system_ips",
                        lambda host: ["127.0.0.1"])
    port = origin.server_port
    sock = socket.create_connection((proxy._bind, proxy.port), timeout=5)
    try:
        sock.sendall(
            f"CONNECT mirror.example:{port} HTTP/1.1\r\n"
            f"Host: mirror.example:{port}\r\n\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(1024)
        assert b"200" in head.split(b"\r\n")[0]
        sock.sendall(
            f"GET /x HTTP/1.1\r\nHost: mirror.example\r\n"
            f"Connection: close\r\n\r\n".encode())
        data = _read_all(sock)
    finally:
        sock.close()
    assert b"PROXIED_OK" in data
    assert proxy.stats["failover"] >= 1  # 连的是解析出的 IP，不是域名本身


def test_resolver_prefers_fastest_and_caches(monkeypatch):
    calls = {"system": 0}
    rtts = {"10.0.0.1": 0.8, "10.0.0.2": 0.15}

    def _sys(host):
        calls["system"] += 1
        return ["10.0.0.1", "10.0.0.2"]

    monkeypatch.setattr(net_boost, "_system_ips", _sys)
    monkeypatch.setattr(net_boost, "_probe_rtt",
                        lambda ip, port: rtts[ip])
    resolver = _Resolver()
    assert resolver.ips("example.com", 443) == ["10.0.0.2", "10.0.0.1"]
    # 第二次命中缓存：不再重复解析
    assert resolver.ips("example.com", 443) == ["10.0.0.2", "10.0.0.1"]
    assert calls["system"] == 1


def test_resolver_keeps_candidates_when_all_probes_fail(monkeypatch):
    """全部探测失败时仍返回候选列表，交给连接阶段换线重试。"""
    monkeypatch.setattr(net_boost, "_system_ips", lambda host: ["10.0.0.1"])
    monkeypatch.setattr(net_boost, "_probe_rtt", lambda ip, port: None)
    monkeypatch.setattr(net_boost, "_doh_ips", lambda host: [])
    resolver = _Resolver()
    assert resolver.ips("dead.example", 443) == ["10.0.0.1"]


def test_bypass_local_and_private_hosts():
    for host in ("localhost", "127.0.0.1", "192.168.1.10", "10.1.2.3", "[::1]"):
        assert net_boost._is_bypass(host), host
    assert not net_boost._is_bypass("store.steampowered.com")


# ---------------------------------------------------------------------------
# 启动注入：应用启动时把代理地址写成内置浏览器读取的环境变量
# ---------------------------------------------------------------------------
def test_start_net_boost_injects_proxy_flag(monkeypatch):
    from dandanzhushou import app as appmod
    from dandanzhushou.config import Settings

    monkeypatch.delenv("DDZS_WEB_PROXY", raising=False)
    settings = Settings()
    settings.net_boost = True
    settings.proxy_url = ""
    proxy = appmod._start_net_boost(settings)
    try:
        assert proxy is not None and proxy.port > 0
        assert os.environ["DDZS_WEB_PROXY"] == f"http://127.0.0.1:{proxy.port}"
    finally:
        proxy.stop()


def test_user_proxy_takes_precedence(monkeypatch):
    """填了自己的加速器就用它，不再启动内置智能代理。"""
    from dandanzhushou import app as appmod
    from dandanzhushou.config import Settings

    monkeypatch.delenv("DDZS_WEB_PROXY", raising=False)
    settings = Settings()
    settings.net_boost = True
    settings.proxy_url = "http://127.0.0.1:7890"
    assert appmod._start_net_boost(settings) is None
    assert os.environ["DDZS_WEB_PROXY"] == "http://127.0.0.1:7890"


def test_net_boost_disabled_and_no_user_proxy(monkeypatch):
    from dandanzhushou import app as appmod
    from dandanzhushou.config import Settings

    monkeypatch.delenv("DDZS_WEB_PROXY", raising=False)
    settings = Settings()
    settings.net_boost = False
    settings.proxy_url = ""
    assert appmod._start_net_boost(settings) is None
    assert "DDZS_WEB_PROXY" not in os.environ


# ---------------------------------------------------------------------------
# 网页层：失败自动重试 + 写法变体
# ---------------------------------------------------------------------------
def test_url_variants_swap_scheme_and_www():
    from dandanzhushou.core.automation.web_ops import WebAutomation
    variants = WebAutomation._url_variants("https://example.com/a?b=1")
    assert "http://example.com/a?b=1" in variants
    assert "https://www.example.com/a?b=1" in variants
    # data:/IP/带端口 不做猜测
    assert WebAutomation._url_variants("data:text/html,<h1>x</h1>") == []
    assert WebAutomation._url_variants("http://127.0.0.1:8000/x") == []


def test_open_retries_then_reports_attempt(monkeypatch):
    """首次失败后应自动重试，成功时在提示里说明是第几次尝试。"""
    from dandanzhushou.core.automation.web_ops import WebAutomation

    calls = []

    class _StubBrowser:
        def reset_download_guard(self):
            return None

        def is_visible(self):
            return True

        def title(self):
            return "T"

    web = WebAutomation()
    web._silent = True
    web._browser = _StubBrowser()

    def _fake(url, timeout_ms):
        calls.append(url)
        return len(calls) >= 3, False

    monkeypatch.setattr(web, "_open_once", _fake)
    monkeypatch.setattr(WebAutomation, "_wait_ms", staticmethod(lambda ms: None))
    msg = web._open("https://example.com")
    assert len(calls) == 3
    assert "第 3 次尝试成功" in msg
    assert "已打开" in msg


def test_open_gives_up_after_bounded_attempts(monkeypatch):
    """失败也不许无限重试：最多 4 次后抛出可读错误。"""
    from dandanzhushou.core.automation import web_ops
    from dandanzhushou.core.automation.web_ops import WebAutomation

    calls = []

    class _StubBrowser:
        def reset_download_guard(self):
            return None

    web = WebAutomation()
    web._silent = True
    web._browser = _StubBrowser()

    monkeypatch.setattr(web, "_open_once",
                        lambda url, timeout_ms: (calls.append(url), (False, False))[1])
    monkeypatch.setattr(WebAutomation, "_wait_ms", staticmethod(lambda ms: None))
    monkeypatch.setattr(WebAutomation, "_diagnose", lambda self, url: ("", ""))
    monkeypatch.setattr(web_ops, "_LOAD_TIMEOUT_MS", 1000)
    with pytest.raises(web_ops.WebAccessError, match="无法打开目标网站"):
        web._open("https://example.com")
    assert len(calls) <= 4
