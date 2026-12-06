# -*- coding: utf-8 -*-
"""支付宝开放平台客户端（RSA2 签名 / OAuth 授权 / 资产账单 / 支付接口）。

只依赖标准库与 cryptography，不引入官方 SDK：
1. 公共参数 + biz_content 按支付宝规则排序拼接后 RSA-SHA256 签名；
2. 支持沙箱与生产网关，默认沙箱（openapi.alipaydev.com）；
3. 覆盖接口：
   - alipay.system.oauth.token            授权码换令牌（用户身份认证）
   - alipay.user.info.share              用户基础信息核验
   - alipay.fund.account.query           查询调用方账户余额
   - alipay.data.dataservice.bill.downloadurl.query  取得账单下载地址
   - alipay.trade.page.pay               电脑网站支付（仅生成收银台跳转 URL）
   - alipay.trade.query                  交易状态查询（支付结果校验）
4. 支付安全：金额/订单号/标题在签名前严格校验；异步回调一律 RSA2 验签，
   验签不通过视为无效回调；转账、退款等其他资金接口仍不开放。

重要边界（接口能力所限，不是实现取舍）：
支付宝不向第三方应用开放「普通个人用户」的账单与余额查询。余额接口只能
查询发起调用的商户自己的账户；账单接口同样面向商户（bill_type=trade 为
收单账单，signcustomer 为商户资金变动账单）。因此本模块统计的是
**已授权商户账户**的消费与余额，不能读取他人个人账单。
"""
from __future__ import annotations

import base64
import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Mapping

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

DEFAULT_GATEWAY = "https://openapi.alipay.com/gateway.do"
SANDBOX_GATEWAY = "https://openapi.alipaydev.com/gateway.do"
DEFAULT_AUTH_URL = "https://openauth.alipay.com/oauth2/publicAppAuthorize.htm"
SANDBOX_AUTH_URL = "https://openauth.alipaydev.com/oauth2/publicAppAuthorize.htm"

_HTTP_TIMEOUT = 15.0
_BILL_TIMEOUT = 30.0

# 支付参数校验：金额格式（最多两位小数，0.01–100000000 元）与订单号字符集
_AMOUNT_RE = re.compile(r"^\d{1,9}(\.\d{1,2})?$")
_OUT_TRADE_NO_RE = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")  # 与网页端 JS \w（仅 ASCII）对齐
_AMOUNT_MIN = 0.01
_AMOUNT_MAX = 100_000_000.0


class AlipayError(RuntimeError):
    """支付宝接口返回错误或本地配置/网络异常。"""

    def __init__(self, message: str, code: str = "", sub_code: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.sub_code = sub_code


@dataclass
class AlipayConfig:
    app_id: str
    private_key: str                # 应用私钥（PKCS#8 PEM 或裸 Base64）
    alipay_public_key: str = ""     # 支付宝公钥，用于验签
    gateway: str = SANDBOX_GATEWAY
    auth_url: str = SANDBOX_AUTH_URL
    redirect_uri: str = "http://127.0.0.1:8765/alipay/callback"

    @property
    def sandbox(self) -> bool:
        return "alipaydev" in self.gateway


# ---------------------------------------------------------------------------
# 签名
# ---------------------------------------------------------------------------
def _normalize_key(raw: str, header: str) -> bytes:
    """把控制台复制出来的裸 Base64 私钥/公钥补成 PEM。"""
    text = (raw or "").strip()
    if not text:
        raise AlipayError("密钥为空")
    if "-----BEGIN" in text:
        return text.encode("utf-8")
    body = "\n".join(text[i:i + 64] for i in range(0, len(text), 64))
    return (f"-----BEGIN {header}-----\n{body}\n"
            f"-----END {header}-----\n").encode("utf-8")


def load_private_key(raw: str) -> rsa.RSAPrivateKey:
    pem = _normalize_key(raw, "PRIVATE KEY")
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except Exception as exc:  # noqa: BLE001 - 统一转换为可读错误
        raise AlipayError(f"应用私钥格式无效：{exc}") from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise AlipayError("应用私钥必须是 RSA 私钥")
    return key


def load_public_key(raw: str) -> rsa.RSAPublicKey:
    pem = _normalize_key(raw, "PUBLIC KEY")
    try:
        key = serialization.load_pem_public_key(pem)
    except Exception as exc:  # noqa: BLE001
        raise AlipayError(f"支付宝公钥格式无效：{exc}") from exc
    if not isinstance(key, rsa.RSAPublicKey):
        raise AlipayError("支付宝公钥必须是 RSA 公钥")
    return key


def build_sign_content(params: dict[str, str],
                       drop: tuple[str, ...] = ("sign",)) -> str:
    """按支付宝规则生成待签名串：剔除指定键与空值，按键名升序。

    请求签名：只剔除 sign（sign_type 参与签名）；
    响应验签：sign 与 sign_type 都不参与。
    """
    items = [(k, v) for k, v in params.items()
             if k not in drop and v not in (None, "")]
    items.sort(key=lambda kv: kv[0])
    return "&".join(f"{k}={v}" for k, v in items)


def sign(params: dict[str, str], private_key: str) -> str:
    content = build_sign_content(params)
    key = load_private_key(private_key)
    signature = key.sign(content.encode("utf-8"), padding.PKCS1v15(),
                         hashes.SHA256())
    return base64.b64encode(signature).decode("ascii")


def verify(params: dict[str, str], public_key: str) -> bool:
    """校验支付宝响应签名；未配置公钥时跳过（返回 True）。"""
    if not (public_key or "").strip():
        return True
    signature = params.get("sign") or ""
    if not signature:
        return False
    content = build_sign_content(params, drop=("sign", "sign_type"))
    try:
        key = load_public_key(public_key)
        key.verify(base64.b64decode(signature), content.encode("utf-8"),
                   padding.PKCS1v15(), hashes.SHA256())
        return True
    except Exception:  # noqa: BLE001 - 验签失败只意味着不可信
        return False


# ---------------------------------------------------------------------------
# 请求
# ---------------------------------------------------------------------------
class AlipayClient:
    def __init__(self, config: AlipayConfig) -> None:
        if not config.app_id.strip():
            raise AlipayError("未填写应用 APPID")
        self.config = config

    # ---- 通用 ----
    def _common(self, method: str, auth_token: str = "") -> dict[str, str]:
        params = {
            "app_id": self.config.app_id.strip(),
            "method": method,
            "format": "JSON",
            "charset": "utf-8",
            "sign_type": "RSA2",
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "version": "1.0",
        }
        if auth_token:
            params["auth_token"] = auth_token
        return params

    def _post(self, params: dict[str, str], method: str) -> dict:
        body = urllib.parse.urlencode(params).encode("utf-8")
        req = urllib.request.Request(
            self.config.gateway, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
                     "User-Agent": "DandanZhushou-Alipay/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8", "ignore")
        except Exception as exc:  # noqa: BLE001
            raise AlipayError(f"无法连接支付宝网关：{exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise AlipayError("支付宝网关返回内容无法解析") from exc
        if "error_response" in data:
            err = data["error_response"]
            raise AlipayError(
                f"{err.get('sub_msg') or err.get('msg') or '接口调用失败'}",
                str(err.get("code", "")), str(err.get("sub_code", "")))
        key = method.replace(".", "_") + "_response"
        payload = data.get(key)
        if not isinstance(payload, dict):
            raise AlipayError("支付宝网关返回结构异常")
        if verify(payload, self.config.alipay_public_key) is False:
            raise AlipayError("支付宝响应验签失败，已中止处理")
        return payload

    def call(self, method: str, biz: dict | None = None,
             auth_token: str = "") -> dict:
        params = self._common(method, auth_token)
        if biz:
            params["biz_content"] = json.dumps(biz, ensure_ascii=False,
                                               separators=(",", ":"))
        params["sign"] = sign(params, self.config.private_key)
        return self._post(params, method)

    # ---- 授权 ----
    def authorize_url(self, state: str = "ddzs") -> str:
        query = urllib.parse.urlencode({
            "app_id": self.config.app_id.strip(),
            "scope": "auth_user",
            "redirect_uri": self.config.redirect_uri,
            "state": state,
        })
        return f"{self.config.auth_url}?{query}"

    def exchange_code(self, auth_code: str) -> dict:
        """授权码换令牌。返回 access_token / refresh_token / user_id / expires_in。"""
        code = (auth_code or "").strip()
        if not code:
            raise AlipayError("授权码为空")
        params = self._common("alipay.system.oauth.token")
        params["grant_type"] = "authorization_code"
        params["code"] = code
        params["sign"] = sign(params, self.config.private_key)
        return self._post(params, "alipay.system.oauth.token")

    def refresh_access_token(self, refresh_token: str) -> dict:
        token = (refresh_token or "").strip()
        if not token:
            raise AlipayError("刷新令牌为空")
        params = self._common("alipay.system.oauth.token")
        params["grant_type"] = "refresh_token"
        params["refresh_token"] = token
        params["sign"] = sign(params, self.config.private_key)
        return self._post(params, "alipay.system.oauth.token")

    # ---- 资产 ----
    def query_balance(self, auth_token: str = "") -> dict:
        """查询调用方账户的可用余额与冻结金额（单位：元）。"""
        return self.call("alipay.fund.account.query", {}, auth_token)

    # ---- 账单 ----
    def bill_download_url(self, bill_type: str, bill_date: str,
                          auth_token: str = "") -> str:
        """bill_type: trade（收单账单）| signcustomer（商户资金变动）；日期格式 yyyy-MM 或 yyyy-MM-dd。"""
        payload = self.call(
            "alipay.data.dataservice.bill.downloadurl.query",
            {"bill_type": bill_type, "bill_date": bill_date},
            auth_token,
        )
        url = str(payload.get("bill_download_url") or "")
        if not url:
            raise AlipayError("接口未返回账单下载地址")
        return url

    def download_bill(self, url: str) -> bytes:
        """下载账单文件（链接 30 秒内有效，拿到后立即下载）。"""
        req = urllib.request.Request(url, headers={"User-Agent": "DandanZhushou-Alipay/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=_BILL_TIMEOUT) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001
            raise AlipayError(f"账单下载失败：{exc}") from exc

    # ---- 支付 ----
    @staticmethod
    def _validate_pay_args(out_trade_no: str, total_amount: str,
                           subject: str) -> tuple[str, str, str]:
        """支付参数校验（签名前执行，失败即拒绝，不出网）。"""
        order = (out_trade_no or "").strip()
        if not _OUT_TRADE_NO_RE.match(order):
            raise AlipayError("商户订单号仅允许字母、数字、下划线、中划线，长度 1-64")
        amount = (total_amount or "").strip()
        if not _AMOUNT_RE.match(amount):
            raise AlipayError("金额格式无效，应为最多两位小数的数字")
        value = float(amount)
        if not (_AMOUNT_MIN <= value <= _AMOUNT_MAX):
            raise AlipayError(f"金额需在 {_AMOUNT_MIN}–{_AMOUNT_MAX:.0f} 元之间")
        title = (subject or "").strip()
        if not (1 <= len(title) <= 256):
            raise AlipayError("商品标题长度需为 1-256 字符")
        return order, amount, title

    def trade_page_pay(self, out_trade_no: str, total_amount: str,
                       subject: str, return_url: str = "",
                       notify_url: str = "", timeout_express: str = "15m") -> str:
        """电脑网站支付：生成签名的收银台跳转 URL（GET 方式，无需表单）。

        用户在收银台完成支付后，支付宝会：
        1. 浏览器同步回跳 return_url（带 out_trade_no / trade_no / total_amount）；
        2. 服务端异步 POST notify_url（需验签，见 verify_notify）。
        """
        order, amount, title = self._validate_pay_args(
            out_trade_no, total_amount, subject)
        params = self._common("alipay.trade.page.pay")
        biz = {
            "out_trade_no": order,
            "product_code": "FAST_INSTANT_TRADE_PAY",
            "total_amount": amount,
            "subject": title,
            "timeout_express": (timeout_express or "15m").strip(),
        }
        params["biz_content"] = json.dumps(biz, ensure_ascii=False,
                                           separators=(",", ":"))
        if return_url.strip():
            params["return_url"] = return_url.strip()
        if notify_url.strip():
            params["notify_url"] = notify_url.strip()
        params["sign"] = sign(params, self.config.private_key)
        return f"{self.config.gateway}?{urllib.parse.urlencode(params)}"

    def trade_query(self, out_trade_no: str = "",
                    trade_no: str = "") -> dict:
        """查询交易状态。返回 trade_status / trade_no / out_trade_no /
        total_amount / gmt_payment / buyer_logon_id 等字段。"""
        biz: dict[str, str] = {}
        if (out_trade_no or "").strip():
            biz["out_trade_no"] = out_trade_no.strip()
        if (trade_no or "").strip():
            biz["trade_no"] = trade_no.strip()
        if not biz:
            raise AlipayError("查询交易需提供商户订单号或支付宝交易号")
        return self.call("alipay.trade.query", biz)

    def verify_notify(self, params: Mapping[str, str]) -> bool:
        """校验支付宝异步回调签名。

        官方规则：剔除 sign 与 sign_type 后按 key 升序以 k=v 用 & 拼接，
        用支付宝公钥 RSA2 验签。未配置公钥时一律视为无效（支付场景不跳过）。
        """
        if not (self.config.alipay_public_key or "").strip():
            return False
        data = {str(k): str(v) for k, v in params.items()}
        return verify(data, self.config.alipay_public_key)
