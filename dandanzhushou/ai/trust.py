# -*- coding: utf-8 -*-
"""镜像/替代入口可信度评估（完全离线，不依赖任何云端信誉服务）。

五个维度的离线可行性：

1. **传输与证书**：本机直接对目标主机做 TLS 握手（与浏览器打开网页同类
   的直连，非云服务），证书链/有效期/主机名匹配由系统证书库验证；
2. **域名形态**：纯本地启发式——punycode、IP 字面量、高风险免费 TLD、
   过多连字符/过深子域；
3. **内容一致性**：基于页面结构化摘要（标题层级、正文长度、目标站点
   名称是否出现在页面中——目标名从失败 URL 的主域动态提取，非硬编码）；
4. **恶意特征**：密码框（只降权并提示钓鱼风险，不硬封——真正的镜像服务
   天然带登录框）、表单/iframe 数量异常、域名停放标记；
5. **域名历史 / 用户反馈**：离线环境**无法验证**，诚实地记为「未验证」
   信息项，不参与打分——绝不伪造一个分数假装查过。

输出 0–100 分与等级（高/中/低/风险）。只有传输层硬伤（证书不可信/过期/
域名不匹配）会让 ``blocked`` 为真、由执行引擎直接过滤；其余低分只作为
参考交给 AI，由它结合整页语义决定是否可用。
"""
from __future__ import annotations

import re
import socket
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlparse

# 高风险免费/廉价 TLD（滥用率长期居高的公开共识清单，与具体站点无关）
_RISKY_TLD = frozenset({
    "tk", "ml", "ga", "cf", "gq", "top", "xyz", "click", "link", "work",
    "loan", "win", "bid", "stream", "download", "racing", "date", "faith",
    "review", "party", "science", "accountant", "cricket", "webcam", "cam",
})

_PARKED_MARKERS = (
    "domain for sale", "buy this domain", "此域名", "域名出售", "正在出售",
    "parked free", "godaddy", "hugedomains", "sedoparking",
)

_IP_HOST_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")


@dataclass
class TrustReport:
    score: int                     # 0-100
    level: str                     # 高 / 中 / 低 / 风险
    blocked: bool                  # 命中硬性风险，必须过滤
    reasons: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return f"{self.level}（{self.score}/100）"


def fetch_cert_info(host: str, port: int = 443,
                    timeout: float = 3.0) -> dict:
    """直连目标主机完成一次 TLS 握手并返回证书结论。

    系统证书库已在校验链与主机名：握手成功即代表「证书有效且匹配」；
    失败时把校验错误分类成可读原因（过期/自签名/主机名不匹配/无法验证）。
    """
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
        not_after = datetime.strptime(
            cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(
            tzinfo=timezone.utc)
        days_left = (not_after - datetime.now(timezone.utc)).days
        return {"ok": True, "days_left": days_left}
    except ssl.SSLCertVerificationError as exc:
        msg = str(exc).lower()
        if "expired" in msg:
            reason = "证书已过期"
        elif "self-signed" in msg or "self signed" in msg:
            reason = "自签名证书"
        elif "hostname" in msg or "not valid for" in msg:
            reason = "证书与域名不匹配"
        else:
            reason = "证书不受信任"
        return {"ok": False, "reason": reason}
    except (OSError, ssl.SSLError, ValueError) as exc:
        return {"ok": False, "reason": f"无法完成证书校验（{exc}）"}


def url_shape_score(url: str) -> int:
    """仅凭 URL 形态给出的快速分（0-20），用于没有模型时的候选预排序。

    不联网、不看页面内容，因此只作为「先试哪条」的排序依据，不据此过滤。
    """
    parsed = urlparse(url)
    host = parsed.netloc.split("@")[-1].split(":")[0].lower()
    if not host:
        return 0
    score = 20 if parsed.scheme == "https" else 6
    if _IP_HOST_RE.match(host):
        score -= 15
    if "xn--" in host:
        score -= 15
    labels = [p for p in host.split(".") if p]
    if labels and labels[-1] in _RISKY_TLD:
        score -= 12
    if len(labels) > 3:
        score -= 4
    if host.count("-") >= 3:
        score -= 4
    return max(0, min(20, score))


def _target_token(target: str) -> str:
    """从失败站点的 URL 提取主域名片段（如 archlinux.org → archlinux）。

    用于「页面内容是否提到目标站点」的一致性判断；来源是运行时 URL，
    不是预设站点表，换任何站点都适用。
    """
    host = urlparse(target).netloc.split("@")[-1].split(":")[0]
    parts = [p for p in host.split(".") if p and p != "www"]
    return parts[-2] if len(parts) >= 2 else (parts[0] if parts else "")


def _target_terms(target: str) -> list[str]:
    """从目标（网址或搜索词）提取内容一致性判断用的关键词。

    - 网址：取主域片段（archlinux.org → archlinux）；
    - 搜索词：按空白/标点拆词（「GitHub 镜像站」→ github、镜像站）。
    两种来源都是运行时数据，换任何站点/查询都适用，不维护站点表。
    """
    target = (target or "").strip()
    if not target:
        return []
    if urlparse(target).netloc:
        token = _target_token(target)
        return [token.lower()] if token else []
    return [p.lower() for p in re.split(r"[\s,，、;；/|]+", target)
            if len(p) >= 2]


def evaluate(url: str, digest: dict | None = None, target: str = "",
             cert_fetcher=fetch_cert_info) -> TrustReport:
    """综合评估候选入口的可信度。``digest`` 为 ``web_page_digest`` 的结果。"""
    digest = digest or {}
    reasons: list[str] = []
    blocked = False
    parsed = urlparse(url)
    host = parsed.netloc.split("@")[-1].split(":")[0].lower()
    title = str(digest.get("title") or "")
    text = str(digest.get("text") or "")
    heads = digest.get("heads") or []
    forms = int(digest.get("forms") or 0)
    passwords = int(digest.get("passwords") or 0)
    iframes = int(digest.get("iframes") or 0)

    # 维度 1：传输与证书（30 分）
    transport = 0
    if parsed.scheme == "https" and host:
        info = cert_fetcher(host) if cert_fetcher else {"ok": False,
                                                        "reason": "未校验"}
        if info.get("ok"):
            transport = 24
            days = int(info.get("days_left", 0))
            if days >= 30:
                transport += 6
            else:
                reasons.append(f"证书即将到期（剩 {days} 天）")
                transport += 2
        else:
            reason = str(info.get("reason", "证书校验失败"))
            reasons.append(f"证书问题：{reason}")
            if reason in ("证书已过期", "自签名证书", "证书与域名不匹配"):
                blocked = True
    else:
        reasons.append("未加密 HTTP 连接，内容可被篡改")
    score = transport

    # 维度 2：域名形态（20 分）
    domain = 20
    if _IP_HOST_RE.match(host):
        domain -= 15
        reasons.append("使用裸 IP 而非域名")
    if "xn--" in host:
        domain -= 15
        reasons.append("punycode 域名（常见仿冒手法）")
    labels = [p for p in host.split(".") if p]
    if labels and labels[-1] in _RISKY_TLD:
        domain -= 12
        reasons.append(f"高风险免费域名后缀 .{labels[-1]}")
    if len(labels) > 3:
        domain -= 4
        reasons.append("子域名层级异常深")
    if host.count("-") >= 3:
        domain -= 4
        reasons.append("域名含大量连字符")
    score += max(0, domain)

    # 维度 3：内容一致性（30 分）
    content = 0
    if title.strip():
        content += 8
    if len(text.strip()) >= 200:
        content += 7
    if heads:
        content += 5
    terms = _target_terms(target)
    haystack = (title + " " + " ".join(heads) + " " + text[:400]).lower()
    mismatch = False
    reliable = [t for t in terms if len(t) >= 2]
    if terms and any(t in haystack for t in terms):
        content += 10
    elif reliable:
        # 页面完全没提目标站点/查询关键词 = 内容不符，不是可用入口。
        # 关键词太短（如单字母域名片段）时字符串匹配不可靠，只降分。
        content -= 15
        mismatch = True
        reasons.append("页面未提及目标站点或查询关键词，内容不符")
    elif terms:
        reasons.append("页面未提及目标站点，内容相关性存疑")
    blob = (title + " " + text[:600]).lower()
    if any(m in blob for m in _PARKED_MARKERS):
        content -= 12
        reasons.append("疑似域名停放/出售页")
    score += max(0, content)

    # 维度 4：恶意特征（20 分）
    safe = 20
    if passwords > 0:
        # 密码框本身不是恶意证据：真正的镜像服务（例如需要登录的站点镜像）
        # 天然带登录框，实测 GitHub 镜像 bgithub.xyz 也因此被一刀切判死。
        # 这里只降权并在原因里点明风险，是否可信由 AI 结合整页内容判断；
        # 传输层（证书不可信/过期/域名不匹配）仍是不可绕过的安全底线。
        safe -= 10
        reasons.append("页面含密码输入框（若要求输入目标账号密码需警惕钓鱼）")
    if forms > 3:
        safe -= 5
        reasons.append("页面表单数量异常")
    if iframes > 2:
        safe -= 5
        reasons.append("页面嵌入大量 iframe")
    score += max(0, safe)

    # 维度 5：域名历史/用户反馈——离线不可验证，只记录不打分
    reasons.append("域名历史与用户反馈：离线环境未验证")

    score = max(0, min(100, score))
    if mismatch:
        # 内容不符的页面不是「可用入口」：其他维度再好也不许及格（≤45=低）
        score = min(score, 45)
    if blocked:
        level = "风险"
    elif score >= 75:
        level = "高"
    elif score >= 50:
        level = "中"
    elif score >= 35:
        level = "低"
    else:
        level = "风险"
        blocked = True
    return TrustReport(score=score, level=level, blocked=blocked,
                       reasons=reasons)


#: 执行引擎的过滤门槛：低于此等级（低/风险）的候选直接跳过
REJECT_LEVELS = frozenset({"低", "风险"})
