# -*- coding: utf-8 -*-
"""网络访问失败诊断：把「网页打不开」翻译成具体原因 + 可操作指引。

WebView2 的导航结果只给成功/失败，不告诉失败原因。这里在失败后做一次短时
探测（DNS → TCP → TLS），全程异步、不阻塞界面；把原因归入确定性的类别，
再拼装统一的用户提示——说明原因、给出手动打开的指引、提示可联网搜索替代
入口、给出网络排查与重试建议。

**不内置任何「站点 → 替代渠道」清单**：替代入口由 AI 规划器在失败后自行
判断并联网搜索（见 engine 的 web 重规划闭环），避免清单写多少就只能找多少。

纯函数部分与 Qt 无关，便于单测。
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtNetwork import QAbstractSocket, QDnsLookup, QSslSocket, QTcpSocket

# 各阶段探测预算：失败路径上才执行，尽量短，避免用户等待过久（最长 12s）
_DNS_TIMEOUT_MS = 4000
_TCP_TIMEOUT_MS = 4000
_TLS_TIMEOUT_MS = 4000

# 原因码 → 面向用户的说明。均为确定性描述，不含站点内容。
REASON_TEXT: dict[str, str] = {
    "dns_fail": "域名无法解析（DNS 解析失败）——通常是网络未连接、DNS 服务异常，"
                "或该域名在当前网络被屏蔽",
    "dns_timeout": "DNS 解析超时——网络可能不通，或 DNS 服务器无响应",
    "net_unreachable": "网络不可达——本机网络断开或路由异常，请先确认能正常上网",
    "connect_timeout": "连接目标服务器超时——通常是网络不通、被防火墙拦截，"
                       "或该站点在当前网络被限制访问（境外站点常见）",
    "connect_refused": "目标服务器拒绝连接——服务不可用，或端口被拦截",
    "remote_closed": "连接被对端中断——可能被网络中间设备拦截",
    "tls_fail": "HTTPS 安全连接建立失败——证书校验不通过，或连接被中间设备拦截",
    # 证书类失败细分：镜像站停运后域名常被停放，此时服务器返回的是停放商
    # 的证书，主机名与访问的域名不符——必须与「网络不通」区分开
    "cert_hostname_mismatch": "网站证书与域名不匹配——该域名可能已过期、被停放，"
                              "或已指向别的站点（镜像站停运后常见），不建议继续访问",
    "cert_expired": "网站证书已过期——站点可能已停止维护，请改用其他入口",
    "cert_self_signed": "网站使用自签名证书，无法验证身份，存在被冒充风险",
    "cert_untrusted": "网站证书不受信任——可能是自建证书或证书链不完整；"
                      "也可能是该域名已被停放、指向了别的站点（镜像站停运常见）",
    "load_timeout": "页面加载超时——网络较慢，或该站点在当前网络被限制访问",
    "load_failed": "页面加载失败——网络错误、DNS 或证书问题",
    "blocked": "页面加载失败，但本机网络与 DNS 未见异常——多因区域限制或被拦截，"
               "也可能是站点自身故障",
    "probe_error": "未能自动判断具体原因（可能是网络、DNS、证书、区域限制等问题）",
    "bridge_timeout": "浏览器内核长时间没有响应（网页操作超时）",
}


def describe(code: str) -> str:
    """原因码 → 用户可读的原因说明；未知码按通用失败处理。"""
    return REASON_TEXT.get(code, REASON_TEXT["load_failed"])


# ---------------------------------------------------------------------------
# 纯辅助
# ---------------------------------------------------------------------------
def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def split_url(url: str) -> tuple[str, str, int]:
    """返回 (scheme, host, port)。

    以 scheme 判定是否补 https:// 前缀（不能用 "://" 子串判定：data:/mailto:
    这类 URL 会被误补前缀而解析出假端口）。解析异常一律回退为空 host，
    绝不因诊断本身出错而打断主流程。
    """
    raw = (url or "").strip()
    try:
        parsed = urlparse(raw)
        if not parsed.scheme:
            parsed = urlparse("https://" + raw)
    except ValueError:
        return "https", "", 443
    scheme = (parsed.scheme or "https").lower()
    try:
        host = (parsed.hostname or "").lower()
    except ValueError:
        host = ""
    try:
        port = parsed.port
    except ValueError:
        port = None
    return scheme, host, port or (443 if scheme == "https" else 80)


def build_failure_message(url: str, code: str, detail: str = "") -> str:
    """拼装完整的用户提示：原因 + 手动打开指引 + 替代入口 + 排查与重试。

    不列出任何写死的替代站点——替代入口交由 AI 规划器在失败后联网搜索。
    """
    reason = describe(code)
    lines = [
        f"❌ 无法打开目标网站：{url}",
        f"原因：{reason}{detail}",
        "",
        "你可以这样处理：",
        "1. 手动打开：启动本机浏览器（Chrome / Edge 等），把上面的网址粘贴到"
        "地址栏回车，即可直接打开该网站；",
        "2. 换个渠道：我可以在网上帮你搜索该网站的可用镜像或替代入口"
        "（保持联网即可），你也可以按同样思路自己搜索；",
        "3. 网络排查：确认网络已连接，可尝试切换网络（如手机热点）、更换 DNS"
        "（223.5.5.5 或 114.114.114.114）、必要时重启路由器，然后再试；",
        "4. 想让我重试：网络或访问渠道恢复后，把同样的需求再发我一次，"
        "我会重新执行。",
    ]
    return "\n".join(lines)


def bridge_timeout_message(url: str = "") -> str:
    """网页步骤在主线程侧长时间无响应时的用户提示。"""
    lines = [f"❌ 网页操作超时：{describe('bridge_timeout')}。"]
    if url:
        lines.append(f"目标网址：{url}")
    lines += [
        "你可以这样处理：",
        "1. 手动打开：把目标网址粘贴到本机浏览器（Chrome / Edge）地址栏直接打开；",
        "2. 稍后重试：等浏览器内核恢复后，把同样的需求再发我一次；",
        "3. 若反复出现：重启蛋蛋助手 后再试。",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Qt 异步探测（必须在 GUI 主线程的事件循环内运行，不阻塞界面）
# ---------------------------------------------------------------------------
def _dns_error_enum(name: str):
    return getattr(QDnsLookup.Error, name, None)


def _socket_error_enum(name: str):
    return getattr(QAbstractSocket.SocketError, name, None)


def resolve_host(host: str, timeout_ms: int = _DNS_TIMEOUT_MS) -> str:
    """探测域名解析；可解析（或本就是 IP）返回 ""，否则返回原因码。"""
    if not host:
        return "dns_fail"
    if _is_ip(host):
        return ""
    lookup = QDnsLookup()
    lookup.setType(QDnsLookup.Type.A)
    lookup.setName(host)
    loop = QEventLoop()
    state = {"addrs": [], "timeout": False, "err": None}

    def _finished() -> None:
        state["err"] = lookup.error()
        # Qt6 已移除 QDnsLookup.addresses()（PySide6 6.x 调用会 AttributeError），
        # A 记录改由 hostAddressRecords() 读取
        state["addrs"] = [r.value().toString()
                          for r in lookup.hostAddressRecords()]
        loop.quit()

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(lambda: (state.__setitem__("timeout", True), loop.quit()))
    lookup.finished.connect(_finished)
    timer.start(timeout_ms)
    lookup.lookup()
    loop.exec()
    timer.stop()
    try:
        lookup.finished.disconnect(_finished)
    except (RuntimeError, TypeError):
        pass
    if state["addrs"]:
        return ""
    if state["timeout"] or state["err"] == _dns_error_enum("TimeoutError"):
        return "dns_timeout"
    return "dns_fail"


def _map_socket_error(err) -> str:
    pairs = (
        ("HostNotFoundError", "dns_fail"),
        ("ConnectionRefusedError", "connect_refused"),
        ("SocketTimeoutError", "connect_timeout"),
        ("NetworkError", "net_unreachable"),
        ("RemoteHostClosedError", "remote_closed"),
        ("ConnectionResetError", "remote_closed"),
    )
    for name, code in pairs:
        if err is not None and err == _socket_error_enum(name):
            return code
    return "connect_timeout"


def probe_tcp(host: str, port: int, timeout_ms: int = _TCP_TIMEOUT_MS) -> str:
    """探测 TCP 连接；成功返回 ""，否则返回原因码。"""
    sock = QTcpSocket()
    loop = QEventLoop()
    state = {"code": None}

    def _ok() -> None:
        state["code"] = ""
        loop.quit()

    def _err(_e=None) -> None:
        state["code"] = _map_socket_error(sock.error())
        loop.quit()

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    sock.connected.connect(_ok)
    sock.errorOccurred.connect(_err)
    timer.start(timeout_ms)
    sock.connectToHost(host, port)
    loop.exec()
    timer.stop()
    sock.abort()
    return state["code"] if state["code"] is not None else "connect_timeout"


def classify_ssl_error_texts(texts) -> str:
    """把 TLS 错误描述归类为原因码（纯函数，便于单测）。

    主机名不匹配优先判定：这是「域名过期/被停放」最典型的特征——证书
    本身有效，但签发给了另一个域名。
    """
    lowered = [(t or "").lower() for t in texts]
    for low in lowered:
        if ("hostname" in low or "host name" in low
                or "does not match" in low or "not valid for" in low
                or "subject names" in low):
            return "cert_hostname_mismatch"
    for low in lowered:
        if "expired" in low:
            return "cert_expired"
        if "self-signed" in low or "self signed" in low:
            return "cert_self_signed"
    return "cert_untrusted"


def probe_tls(host: str, port: int, timeout_ms: int = _TLS_TIMEOUT_MS) -> str:
    """探测 HTTPS 握手（含证书校验）；成功返回 ""，否则返回细分原因码。"""
    sock = QSslSocket()
    loop = QEventLoop()
    state = {"code": None}
    pending: list[str] = []

    def _finish_soon() -> None:
        # 证书类信号与 errorOccurred 的先后顺序不固定：稍等 30ms 收集完
        # 再退出事件循环，避免先到的「tls_fail」把细分原因覆盖掉
        QTimer.singleShot(30, loop.quit)

    def _encrypted() -> None:
        state["code"] = ""
        loop.quit()

    def _verify_error(error) -> None:
        pending.append(error.errorString())

    def _ssl_errors(errors) -> None:
        # 不调用 ignoreSslErrors：默认会因证书错误中止握手。这里只把
        # 具体错误分类成可读原因（主机名不匹配=域名可能过期/被停放）
        pending.extend(e.errorString() for e in errors)
        state["code"] = classify_ssl_error_texts(pending)
        _finish_soon()

    def _err(_e=None) -> None:
        state["code"] = (
            classify_ssl_error_texts(pending) if pending else "tls_fail")
        _finish_soon()

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    sock.encrypted.connect(_encrypted)
    sock.peerVerifyError.connect(_verify_error)
    sock.sslErrors.connect(_ssl_errors)
    sock.errorOccurred.connect(_err)
    timer.start(timeout_ms)
    sock.connectToHostEncrypted(host, port)
    loop.exec()
    timer.stop()
    sock.abort()
    return state["code"] if state["code"] is not None else "tls_fail"


def diagnose_network(url: str) -> str:
    """对目标 URL 做链路探测。

    返回原因码：dns_fail / dns_timeout / net_unreachable / connect_timeout /
    connect_refused / remote_closed / tls_fail；返回 ""（空串）表示本机网络与
    DNS 均未见异常，由调用方据此判定为「区域限制/站点故障」类原因；探测本身
    出错时返回 "probe_error"——宁可如实说「未能自动判断」，也绝不把探测失败
    伪装成「链路正常」而误导用户。
    """
    try:
        scheme, host, port = split_url(url)
        if scheme not in ("http", "https") or not host:
            return ""
        code = resolve_host(host)
        if code:
            return code
        code = probe_tcp(host, port)
        if code:
            return code
        if scheme == "https":
            code = probe_tls(host, port)
            if code:
                return code
        return ""
    except Exception:  # noqa: BLE001 - 诊断失败不阻断主流程，但如实标注
        return "probe_error"
