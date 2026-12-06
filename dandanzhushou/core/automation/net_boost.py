# -*- coding: utf-8 -*-
"""内置网络加速：本地智能代理（智能解析 + 多线路优选 + 失败换线）。

设计边界：不使用任何外部节点/服务器，所有连接仍是本机直连目标站点。
代理只做两件事——

1. 解析纠偏：除系统 DNS 外，再用公共 DoH 拿到该域名的其他真实 IP。
   网站「有时能打开、有时打不开」最常见的原因就是解析结果落在不可达的
   CDN 节点上（本地 DNS 缓存/污染/调度抖动），换一个同域 IP 即可恢复；
2. 选路：对候选 IP 逐个做 TCP 快速探测，挑当前最快可达的一条，连接失败
   会自动换下一条并清缓存重新解析。

为什么用本地代理而不是直接改浏览器内核：Chromium（含 Edge WebView2）的
DNS 走系统解析器，运行期无法逐请求指定 IP；挂一个本地 HTTP 代理
（CONNECT 隧道）才能在不改动 TLS(SNI)/证书的前提下自己决定连哪个 IP。

安全：只监听 127.0.0.1，仅供本机内置浏览器使用；本机回环/内网地址直连，
不经过解析逻辑。
"""
from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
import urllib.parse
import urllib.request

# 单个 IP 的 TCP 探测超时（秒）：只用来排序，不承担真正的加载等待
_PROBE_TIMEOUT = 1.2
# 建立上游连接的超时（秒）
_CONNECT_TIMEOUT = 5.0
# 解析结果缓存时长（秒）
_CACHE_TTL = 300.0
# 代理请求头上限，防止恶意/异常请求把内存吃满
_MAX_HEADER = 65536
# 快路径阈值（秒）：系统解析出的最快 IP 在此之内就不再额外查询 DoH，
# 保证正常站点不因「加速」而变慢
_FAST_PATH_RTT = 0.9

# 公共 DoH（JSON 接口）。只列国内可达的解析服务，避免把可用性押在
# 境外基础设施上；任一失败即跳过，绝不影响直连。
_DOH_ENDPOINTS = (
    "https://dns.alidns.com/resolve?name={host}&type=A",
    "https://doh.pub/dns-query?name={host}&type=A",
)


def _system_ips(host: str) -> list[str]:
    """系统解析（只取 IPv4：多数「时好时坏」站点在 IPv6 上是坏路径）。"""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET,
                                   socket.SOCK_STREAM)
    except OSError:
        return []
    out: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in out:
            out.append(ip)
    return out


def _doh_ips(host: str) -> list[str]:
    """用公共 DoH 解析，返回额外候选 IP；失败返回空列表。"""
    for tpl in _DOH_ENDPOINTS:
        url = tpl.format(host=urllib.parse.quote(host))
        req = urllib.request.Request(
            url, headers={"Accept": "application/dns-json",
                          "User-Agent": "ddzs-netboost"})
        try:
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001 - 任何一个解析服务失败都不影响主流程
            continue
        ips = [str(a.get("data")) for a in (data.get("Answer") or [])
               if a.get("type") == 1 and a.get("data")]
        # 只保留合法 IPv4 字面量，避免把 CNAME 等条目当 IP 使用
        valid = []
        for ip in ips:
            try:
                ipaddress.IPv4Address(ip)
            except ValueError:
                continue
            if ip not in valid:
                valid.append(ip)
        if valid:
            return valid
    return []


def _probe_rtt(ip: str, port: int) -> float | None:
    """测一次 TCP 握手耗时；不可达返回 None。"""
    started = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(_PROBE_TIMEOUT)
    try:
        sock.connect((ip, port))
        return time.perf_counter() - started
    except OSError:
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _rank_ips(ips: list[str], port: int) -> list[str]:
    """并发探测后按耗时排序；全部不可达时保持原顺序（交由连接阶段重试）。"""
    if len(ips) <= 1:
        return list(ips)
    results: dict[str, float] = {}
    lock = threading.Lock()

    def _run(ip: str) -> None:
        rtt = _probe_rtt(ip, port)
        if rtt is not None:
            with lock:
                results[ip] = rtt

    threads = [threading.Thread(target=_run, args=(ip,), daemon=True)
               for ip in ips]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=_PROBE_TIMEOUT + 0.8)
    reachable = sorted(results, key=lambda ip: results[ip])
    return reachable or list(ips)


def _is_bypass(host: str) -> bool:
    """本机/内网直连，不做解析与优选。"""
    h = host.strip("[]").lower()
    if not h or h == "localhost" or h.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


class _Resolver:
    """按主机缓存「已排序 IP 列表」，避免每个子资源都重新探测。"""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, int], tuple[float, list[str]]] = {}
        self._lock = threading.Lock()

    def invalidate(self, host: str, port: int) -> None:
        with self._lock:
            self._cache.pop((host, port), None)

    def ips(self, host: str, port: int, force_doh: bool = False) -> list[str]:
        key = (host, port)
        now = time.time()
        if not force_doh:
            with self._lock:
                hit = self._cache.get(key)
            if hit and hit[0] > now:
                return list(hit[1])

        system = _system_ips(host)
        ranked = _rank_ips(system, port)
        best = None
        if ranked:
            rtt = _probe_rtt(ranked[0], port)
            best = rtt
        if best is not None and best <= _FAST_PATH_RTT and not force_doh:
            result = ranked
        else:
            # 慢路径/全不可达：用 DoH 补齐候选再排一次
            merged = list(system)
            for ip in _doh_ips(host):
                if ip not in merged:
                    merged.append(ip)
            result = _rank_ips(merged, port) if merged else []
        with self._lock:
            self._cache[key] = (now + _CACHE_TTL, list(result))
        return result


class SmartProxy:
    """本地 HTTP 代理：CONNECT 隧道 + 普通 HTTP 转发。"""

    def __init__(self, bind: str = "127.0.0.1") -> None:
        self._bind = bind
        self._srv: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._resolver = _Resolver()
        self.port = 0
        self.stats = {"connect": 0, "http": 0, "doh": 0,
                      "failover": 0, "errors": 0}
        self._stats_lock = threading.Lock()

    # ---- 生命周期 ----
    def start(self) -> "SmartProxy":
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self._bind, 0))
        srv.listen(64)
        srv.settimeout(0.5)
        self._srv = srv
        self.port = srv.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop,
                                        name="net-boost", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._srv is not None:
            try:
                self._srv.close()
            except OSError:
                pass
        self._srv = None

    @property
    def url(self) -> str:
        return f"http://{self._bind}:{self.port}"

    def _bump(self, key: str) -> None:
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + 1

    # ---- 接入 ----
    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            conn.settimeout(15)
            data = b""
            while b"\r\n\r\n" not in data and len(data) < _MAX_HEADER:
                chunk = conn.recv(8192)
                if not chunk:
                    return
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.split(b"\r\n")
            if not lines or not lines[0]:
                return
            try:
                method, target, version = lines[0].decode("latin-1").split(" ")
            except ValueError:
                return

            if method.upper() == "CONNECT":
                host, port = self._split_target(target)
                upstream = self._connect(host, port, conn)
                if upstream is None:
                    return
                self._bump("connect")
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self._relay(conn, upstream, rest)
            else:
                self._bump("http")
                self._forward_http(conn, data, lines, method, target,
                                   version, rest)
        except Exception:  # noqa: BLE001 - 单个连接异常只影响它自己
            self._bump("errors")
        finally:
            for sock in (conn, upstream):
                if sock is None:
                    continue
                try:
                    sock.close()
                except OSError:
                    pass

    @staticmethod
    def _split_target(target: str) -> tuple[str, int]:
        target = target.strip()
        if target.startswith("["):
            host, _, tail = target[1:].partition("]")
            port = int(tail.lstrip(":") or 443)
            return host, port
        if ":" in target:
            host, _, port_text = target.rpartition(":")
            try:
                return host, int(port_text)
            except ValueError:
                return host, 443
        return target, 443

    # ---- 上游连接（核心：换 IP / 换解析）----
    def _connect(self, host: str, port: int,
                 client: socket.socket) -> socket.socket | None:
        if _is_bypass(host):
            try:
                return socket.create_connection((host, port),
                                                timeout=_CONNECT_TIMEOUT)
            except OSError:
                self._gateway_error(client)
                return None

        ips = self._resolver.ips(host, port)
        for ip in ips:
            sock = self._try_ip(ip, port)
            if sock is not None:
                if ip != host:
                    self._bump("failover")
                return sock

        # 首轮全失败：多半是缓存的解析已失效，强制重新解析（含 DoH）再来一轮
        self._resolver.invalidate(host, port)
        ips = self._resolver.ips(host, port, force_doh=True)
        if _doh_ips(host):
            self._bump("doh")
        for ip in ips:
            sock = self._try_ip(ip, port)
            if sock is not None:
                self._bump("failover")
                return sock
        self._gateway_error(client)
        return None

    @staticmethod
    def _try_ip(ip: str, port: int) -> socket.socket | None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(_CONNECT_TIMEOUT)
        try:
            sock.connect((ip, port))
            return sock
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
            return None

    @staticmethod
    def _gateway_error(client: socket.socket) -> None:
        try:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n"
                           b"Content-Length: 0\r\n"
                           b"Connection: close\r\n\r\n")
        except OSError:
            pass

    # ---- 普通 HTTP（绝对 URI）转发 ----
    def _forward_http(self, client, data, lines, method, target, version,
                      rest) -> None:
        if not target.lower().startswith(("http://", "https://")):
            # 浏览器在代理模式下发的应是绝对 URI；收到源站格式时用 Host 头兜底
            host = ""
            for line in lines[1:]:
                if line.lower().startswith(b"host:"):
                    host = line.split(b":", 1)[1].strip().decode("latin-1")
                    break
            if not host:
                self._gateway_error(client)
                return
            target = f"http://{host}/"
        parts = urllib.parse.urlsplit(target)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        upstream = self._connect(host, port, client)
        if upstream is None:
            return
        try:
            keep = []
            for line in lines[1:]:
                low = line.lower()
                if low.startswith((b"proxy-connection:", b"connection:")):
                    continue
                keep.append(line)
            new_head = (f"{method} {path} {version}\r\n").encode("latin-1")
            new_head += b"\r\n".join(keep)
            new_head += b"\r\nConnection: close\r\n\r\n"
            upstream.sendall(new_head + rest)
            self._relay(client, upstream, b"")
        finally:
            try:
                upstream.close()
            except OSError:
                pass

    # ---- 双向字节搬运 ----
    @staticmethod
    def _relay(client: socket.socket, upstream: socket.socket,
               initial: bytes) -> None:
        if initial:
            try:
                upstream.sendall(initial)
            except OSError:
                return

        def _pump(src: socket.socket, dst: socket.socket) -> None:
            try:
                while True:
                    chunk = src.recv(65536)
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        up_thread = threading.Thread(target=_pump, args=(client, upstream),
                                     daemon=True)
        up_thread.start()
        _pump(upstream, client)
        up_thread.join(timeout=60)


def start(bind: str = "127.0.0.1") -> SmartProxy | None:
    """启动内置加速代理；任何异常都返回 None，绝不影响应用启动。"""
    try:
        return SmartProxy(bind).start()
    except Exception:  # noqa: BLE001 - 加速器不可用时应用照常运行
        return None
