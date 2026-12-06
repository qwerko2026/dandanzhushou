# -*- coding: utf-8 -*-
"""支付宝开放平台 · 本机桥接（供网页版调用）。

存在意义：浏览器不能持有应用私钥，支付宝网关也不支持跨域。所以网页版
只调用本机 127.0.0.1 上的这个桥接，私钥、令牌、账单下载全在本机完成，
浏览器拿到的只是脱敏后的查询结果。

安全约定：
1. 全部端点要求 Bearer Token（与桌面版本地 API 同一令牌）；
   例外：/alipay/pay/notify 是支付宝服务器回调入口，以 RSA2 验签作为鉴权；
2. 支付能力按用户明确授权开通：仅电脑网站支付（生成收银台 URL）、
   交易查询与回调验签；转账、退款等其他资金接口仍不开放；
3. 令牌只在本机进程内与加密文件中，绝不下发给浏览器；
4. 浏览器侧只存查询结果，不存私钥、不存 access_token。
"""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from dandanzhushou.alipay.client import AlipayError
from dandanzhushou.alipay.service import AlipayService
from dandanzhushou.security import audit

# 允许调用本机桥接的页面来源：QMuse 发布域名与本机开发端口。
# 只放行这些来源，避免任何第三方网页借用户浏览器读取本机数据。
ALLOWED_ORIGIN_REGEX = (
    r"^https://([a-z0-9-]+\.)*(qmuse\.pub|qmuse\.cn)$"
    r"|^http://(localhost|127\.0\.0\.1)(:\d+)?$"
)


def install_cors(app) -> None:
    """给本地 API 挂上受限 CORS（不启用 cookie 凭据，仅 Authorization 头）。

    allow_private_network=True：Chrome 的私有网络访问（PNA）要求公网 https
    页面访问 127.0.0.1 时，本机服务在预检中显式允许，否则网页端会被拦。
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=ALLOWED_ORIGIN_REGEX,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        allow_credentials=False,
        allow_private_network=True,
        max_age=600,
    )


class AuthCodeIn(BaseModel):
    code: str = Field(min_length=1, max_length=512)


class PayCreateIn(BaseModel):
    out_trade_no: str = Field(min_length=1, max_length=64)
    total_amount: str = Field(min_length=1, max_length=16)
    subject: str = Field(min_length=1, max_length=256)
    return_url: str = Field(default="", max_length=512)
    notify_url: str = Field(default="", max_length=512)
    timeout_express: str = Field(default="15m", max_length=8)


class PayQueryIn(BaseModel):
    out_trade_no: str = Field(default="", max_length=64)
    trade_no: str = Field(default="", max_length=64)


def _mask_user(user_id: str) -> str:
    """用户 ID 脱敏：只留头尾各 2 位。"""
    value = (user_id or "").strip()
    if not value:
        return ""
    if len(value) <= 6:
        return "已授权"
    return f"{value[:2]}****{value[-2:]}"


def _report_dict(report) -> dict:
    return {
        "month": report.month,
        "total_expense": round(float(report.total_expense), 2),
        "total_income": round(float(report.total_income), 2),
        "count": int(report.count),
        "by_category": [{"name": n, "amount": round(float(a), 2)}
                        for n, a in report.by_category],
        "top_expenses": [asdict(r) for r in report.top_expenses],
        "records": [asdict(r) for r in report.records],
        "days": list(report.days),
    }


class AlipayBridge:
    """把 AlipayService 包装成只读 HTTP 端点。"""

    def __init__(self, settings) -> None:
        self.settings = settings
        self._service: AlipayService | None = None

    def service(self) -> AlipayService:
        if self._service is None:
            self._service = AlipayService(self.settings)
        return self._service

    # ---- 路由 ----
    def register(self, router: APIRouter, auth_dep) -> None:
        @router.get("/alipay/status", dependencies=[Depends(auth_dep)],
                    tags=["支付宝"], summary="接入状态（凭据来源/授权状态，只读）")
        def alipay_status() -> dict:
            svc = self.service()
            source = svc.credentials_source()
            return {
                "configured": source != "",
                "credentials_source": source,      # custom / preset / ''
                "authorized": svc.is_authorized(),
                "user": _mask_user(svc.authorized_user()),
                "sandbox": "alipaydev" in (
                    getattr(self.settings, "alipay_gateway", "") or ""),
                "bill_type": getattr(self.settings, "alipay_bill_type",
                                     "signcustomer") or "signcustomer",
                "readonly": False,
                "allowed_methods": [
                    "alipay.system.oauth.token",
                    "alipay.user.info.share",
                    "alipay.fund.account.query",
                    "alipay.data.dataservice.bill.downloadurl.query",
                    "alipay.trade.page.pay",
                    "alipay.trade.query",
                ],
            }

        @router.get("/alipay/authorize-url", dependencies=[Depends(auth_dep)],
                    tags=["支付宝"], summary="生成支付宝授权链接（只读）")
        def alipay_authorize_url() -> dict:
            try:
                url = self.service().authorize_url()
            except AlipayError as exc:
                audit.record("ALIPAY", category="authorize_url_failed")
                raise HTTPException(400, str(exc))
            return {"url": url, "expires_in": 600}

        @router.post("/alipay/authorize", dependencies=[Depends(auth_dep)],
                     tags=["支付宝"], summary="授权码换令牌（只读）")
        def alipay_authorize(payload: AuthCodeIn) -> dict:
            try:
                user_id = self.service().complete_authorization(payload.code)
            except AlipayError as exc:
                audit.record("ALIPAY", category="authorize_failed")
                raise HTTPException(400, str(exc))
            return {"ok": True, "user": _mask_user(user_id)}

        @router.get("/alipay/balance", dependencies=[Depends(auth_dep)],
                    tags=["支付宝"], summary="查询账户余额（只读）")
        def alipay_balance() -> dict:
            try:
                return self.service().balance()
            except AlipayError as exc:
                raise HTTPException(400, str(exc))

        @router.get("/alipay/report", dependencies=[Depends(auth_dep)],
                    tags=["支付宝"], summary="拉取月度账单（只读，内存不落盘）")
        def alipay_report(month: str = "") -> dict:
            try:
                return _report_dict(self.service().monthly_report(month))
            except AlipayError as exc:
                raise HTTPException(400, str(exc))

        @router.get("/alipay/advice", dependencies=[Depends(auth_dep)],
                    tags=["支付宝"], summary="基于账单生成建议（只读）")
        def alipay_advice(month: str = "") -> dict:
            svc = self.service()
            try:
                report = svc.monthly_report(month)
                balance = svc.balance()
                items = svc.advice(report, balance)
            except AlipayError as exc:
                raise HTTPException(400, str(exc))
            return {
                "month": report.month,
                "balance": balance,
                "advice": [asdict(item) for item in items],
            }

        @router.post("/alipay/logout", dependencies=[Depends(auth_dep)],
                     tags=["支付宝"], summary="解除授权并清空内存缓存")
        def alipay_logout() -> dict:
            self.service().logout()
            return {"ok": True}

        @router.post("/alipay/purge", dependencies=[Depends(auth_dep)],
                     tags=["支付宝"], summary="紧急清除：令牌与内存账单立即销毁")
        def alipay_purge() -> dict:
            svc = self.service()
            svc.logout()
            # 清掉仍在内存中的账单缓存对象，等待 GC 回收
            try:
                svc._cache.clear()  # noqa: SLF001 - 同包内紧急清除
            except Exception:  # noqa: BLE001
                pass
            audit.record("ALIPAY", category="emergency_purge")
            return {"ok": True, "purged": True}

        # ---- 支付（电脑网站支付，按用户明确授权开通） ----
        @router.post("/alipay/pay/create", dependencies=[Depends(auth_dep)],
                     tags=["支付宝"], summary="创建支付：返回签名的收银台跳转 URL")
        def alipay_pay_create(payload: PayCreateIn) -> dict:
            try:
                url = self.service().create_page_pay(
                    payload.out_trade_no, payload.total_amount, payload.subject,
                    return_url=payload.return_url, notify_url=payload.notify_url,
                    timeout_express=payload.timeout_express)
            except AlipayError as exc:
                raise HTTPException(400, str(exc))
            return {"ok": True, "pay_url": url, "out_trade_no": payload.out_trade_no}

        @router.post("/alipay/pay/query", dependencies=[Depends(auth_dep)],
                     tags=["支付宝"], summary="查询交易状态（支付结果校验）")
        def alipay_pay_query(payload: PayQueryIn) -> dict:
            if not payload.out_trade_no.strip() and not payload.trade_no.strip():
                raise HTTPException(400, "查询交易需提供商户订单号或支付宝交易号")
            try:
                return self.service().query_trade(
                    payload.out_trade_no, payload.trade_no)
            except AlipayError as exc:
                raise HTTPException(400, str(exc))

        @router.post("/alipay/pay/notify", tags=["支付宝"],
                     summary="支付宝异步回调入口（RSA2 验签，无需 Bearer）")
        async def alipay_pay_notify(request: Request) -> PlainTextResponse:
            """支付宝服务器 POST 回调。以验签作为鉴权：
            验签通过且交易成功返回 success，其余一律 failure。"""
            form = await request.form()
            params = {str(k): str(v) for k, v in form.items()}
            if not self.service().verify_pay_notify(params):
                audit.record("ALIPAY", category="pay_notify_rejected")
                return PlainTextResponse("failure")
            status = str(params.get("trade_status", ""))
            if status in ("TRADE_SUCCESS", "TRADE_FINISHED"):
                audit.record("ALIPAY", category="pay_notify_success",
                             ref_digest=audit.digest(
                                 str(params.get("out_trade_no", ""))))
                return PlainTextResponse("success")
            audit.record("ALIPAY", category="pay_notify_ignored")
            return PlainTextResponse("failure")


__all__ = ["AlipayBridge", "install_cors"]
