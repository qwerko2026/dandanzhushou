# -*- coding: utf-8 -*-
"""支付宝接入编排：配置、授权、余额、账单与分析建议。

安全约定：
- 应用私钥、支付宝公钥、access_token/refresh_token 一律以 AES-256-GCM
  密文存放（与凭据库共用主密钥），settings.json 中不出现任何密钥；
- 任何对外请求都带超时；令牌过期自动用 refresh_token 换新；
- 账单与统计结果只保存在内存，不落盘，退出即消失。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

from dandanzhushou.alipay.advisor import Advice, build_advice
from dandanzhushou.alipay.bills import (MonthlyReport, enrich_records,
                                        merge_reports, parse_bill_bytes,
                                        report_from_records)
from dandanzhushou.alipay.client import (AlipayClient, AlipayConfig,
                                         AlipayError)
from dandanzhushou.config import ALIPAY_SECRET_FILE
from dandanzhushou.security import audit, crypto

_REPORT_CACHE_TTL = 300.0


def _preset_path() -> Path:
    """发布方预置接入凭据的位置。

    预置后普通用户开箱即可「一键接入」，完全不需要注册开放平台、
    不需要开发者资质：安装包内（exe 同目录）放 alipay_preset.json 即可。
    开发态则读项目根目录同名文件。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "alipay_preset.json"
    return Path(__file__).resolve().parents[2] / "alipay_preset.json"


def load_preset() -> dict:
    """读取发布方预置凭据；缺失或字段不全时返回空 dict。"""
    try:
        data = json.loads(_preset_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 没有预置是正常情况
        return {}
    if not isinstance(data, dict):
        return {}
    if not str(data.get("app_id", "") or "").strip():
        return {}
    if not str(data.get("private_key", "") or "").strip():
        return {}
    return data


def _load_secrets() -> dict:
    if not ALIPAY_SECRET_FILE.exists():
        return {}
    raw = ALIPAY_SECRET_FILE.read_bytes()
    if not raw:
        return {}
    try:
        return json.loads(crypto.decrypt(raw).decode("utf-8"))
    except Exception:  # noqa: BLE001 - 密文损坏不应让页面崩溃
        audit.record("ALIPAY", category="secrets_corrupt")
        return {}


def _save_secrets(data: dict) -> None:
    ALIPAY_SECRET_FILE.write_bytes(
        crypto.encrypt(json.dumps(data, ensure_ascii=False).encode("utf-8")))


class AlipayService:
    """一个实例对应一个授权会话；线程安全（内部串行化）。"""

    def __init__(self, settings) -> None:
        self.settings = settings
        self._lock = threading.RLock()
        self._cache: dict[str, tuple[float, MonthlyReport]] = {}

    # ---- 配置 ----
    def _has_custom_credentials(self) -> bool:
        secrets = _load_secrets()
        return bool((getattr(self.settings, "alipay_app_id", "") or "").strip()
                    and secrets.get("private_key"))

    def credentials_source(self) -> str:
        """凭据来源：custom（用户在向导中填写）> preset（发布方预置）> ''。"""
        if self._has_custom_credentials():
            return "custom"
        if load_preset():
            return "preset"
        return ""

    def config(self) -> AlipayConfig:
        if self._has_custom_credentials():
            secrets = _load_secrets()
            app_id = (getattr(self.settings, "alipay_app_id", "") or "").strip()
            gateway = (getattr(self.settings, "alipay_gateway", "") or
                       "https://openapi.alipaydev.com/gateway.do")
            return AlipayConfig(
                app_id=app_id,
                private_key=secrets["private_key"],
                alipay_public_key=secrets.get("alipay_public_key", ""),
                gateway=gateway,
                auth_url=("https://openauth.alipaydev.com/oauth2/publicAppAuthorize.htm"
                          if "alipaydev" in gateway
                          else "https://openauth.alipay.com/oauth2/publicAppAuthorize.htm"),
                redirect_uri=(getattr(self.settings, "alipay_redirect_uri", "") or
                              "http://127.0.0.1:8765/alipay/callback"),
            )
        preset = load_preset()
        if not preset:
            raise AlipayError(
                "尚未配置支付宝接入：打开下方「接入向导」，按 4 步图文指引完成"
                "（约 10 分钟，不需要编程）。")
        gateway = str(preset.get("gateway", "") or
                      "https://openapi.alipaydev.com/gateway.do").strip()
        return AlipayConfig(
            app_id=str(preset["app_id"]).strip(),
            private_key=str(preset["private_key"]).strip(),
            alipay_public_key=str(preset.get("alipay_public_key", "") or ""),
            gateway=gateway,
            auth_url=("https://openauth.alipaydev.com/oauth2/publicAppAuthorize.htm"
                      if "alipaydev" in gateway
                      else "https://openauth.alipay.com/oauth2/publicAppAuthorize.htm"),
            redirect_uri=str(preset.get("redirect_uri", "") or
                           "http://127.0.0.1:8765/alipay/callback").strip(),
        )

    def save_credentials(self, app_id: str, private_key: str,
                         alipay_public_key: str) -> None:
        """保存接入凭据（密钥加密落盘）；同时写回 APPID 到设置。"""
        secrets = _load_secrets()
        secrets["private_key"] = (private_key or "").strip()
        secrets["alipay_public_key"] = (alipay_public_key or "").strip()
        _save_secrets(secrets)
        self.settings.alipay_app_id = (app_id or "").strip()
        audit.record("ALIPAY", category="credentials_saved")

    def has_credentials(self) -> bool:
        return self.credentials_source() != ""

    def client(self) -> AlipayClient:
        return AlipayClient(self.config())

    # ---- 授权 ----
    def authorize_url(self, state: str = "ddzs") -> str:
        with self._lock:
            return self.client().authorize_url(state)

    def is_authorized(self) -> bool:
        secrets = _load_secrets()
        return bool(secrets.get("access_token") or secrets.get("refresh_token"))

    def authorized_user(self) -> str:
        return _load_secrets().get("user_id", "")

    def complete_authorization(self, auth_code: str) -> str:
        """授权码换令牌并加密保存；返回授权用户 ID。"""
        with self._lock:
            payload = self.client().exchange_code(auth_code)
            self._store_token(payload)
            audit.record("ALIPAY", category="authorized")
            return str(payload.get("user_id", ""))

    def refresh(self) -> str:
        with self._lock:
            secrets = _load_secrets()
            refresh_token = secrets.get("refresh_token", "")
            if not refresh_token:
                raise AlipayError("尚未授权，请先完成支付宝授权")
            payload = self.client().refresh_access_token(refresh_token)
            self._store_token(payload, keep_refresh=True)
            return str(payload.get("access_token", ""))

    def logout(self) -> None:
        with self._lock:
            secrets = _load_secrets()
            for key in ("access_token", "refresh_token", "user_id", "expires_at"):
                secrets.pop(key, None)
            _save_secrets(secrets)
            self._cache.clear()
            audit.record("ALIPAY", category="unauthorized")

    def _store_token(self, payload: dict, keep_refresh: bool = False) -> None:
        secrets = _load_secrets()
        access = str(payload.get("access_token", ""))
        if access:
            secrets["access_token"] = access
        new_refresh = str(payload.get("refresh_token", ""))
        if new_refresh:
            secrets["refresh_token"] = new_refresh
        elif not keep_refresh:
            secrets.setdefault("refresh_token", "")
        if payload.get("user_id"):
            secrets["user_id"] = str(payload["user_id"])
        try:
            expires_in = int(payload.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0
        secrets["expires_at"] = time.time() + max(0, expires_in) - 60
        _save_secrets(secrets)

    def _access_token(self) -> str:
        secrets = _load_secrets()
        token = secrets.get("access_token", "")
        expires_at = float(secrets.get("expires_at") or 0)
        if not token or expires_at <= 0 or time.time() >= expires_at:
            token = self.refresh()
        return token

    # ---- 资产 ----
    def balance(self) -> dict:
        with self._lock:
            payload = self.client().query_balance(self._access_token())
        return {
            "available_amount": float(payload.get("available_amount") or 0),
            "freeze_amount": float(payload.get("freeze_amount") or 0),
            "currency": payload.get("currency") or "CNY",
        }

    # ---- 支付 ----
    def create_page_pay(self, out_trade_no: str, total_amount: str,
                        subject: str, return_url: str = "",
                        notify_url: str = "", timeout_express: str = "15m") -> str:
        """生成电脑网站支付的收银台跳转 URL（已签名）。"""
        with self._lock:
            url = self.client().trade_page_pay(
                out_trade_no, total_amount, subject,
                return_url=return_url, notify_url=notify_url,
                timeout_express=timeout_express)
        audit.record("ALIPAY", category="pay_created",
                     ref_digest=audit.digest(out_trade_no))
        return url

    def query_trade(self, out_trade_no: str = "",
                    trade_no: str = "") -> dict:
        """查询交易状态，返回脱敏后的关键字段（支付凭证用）。"""
        with self._lock:
            payload = self.client().trade_query(out_trade_no, trade_no)
        buyer = str(payload.get("buyer_logon_id") or "")
        if "@" in buyer:
            name, _, domain = buyer.partition("@")
            buyer = f"{name[:2]}***@{domain}" if len(name) > 2 else f"***@{domain}"
        elif len(buyer) > 6:
            buyer = f"{buyer[:3]}****{buyer[-2:]}"
        result = {
            "out_trade_no": str(payload.get("out_trade_no") or ""),
            "trade_no": str(payload.get("trade_no") or ""),
            "trade_status": str(payload.get("trade_status") or ""),
            "total_amount": str(payload.get("total_amount") or ""),
            "receipt_amount": str(payload.get("receipt_amount") or ""),
            "buyer_logon_id": buyer,
            "buyer_user_id": _mask_id(str(payload.get("buyer_user_id") or "")),
            "gmt_payment": str(payload.get("gmt_payment") or ""),
            "send_pay_date": str(payload.get("send_pay_date") or ""),
        }
        audit.record("ALIPAY", category="pay_queried",
                     ref_digest=audit.digest(result["out_trade_no"]))
        return result

    def verify_pay_notify(self, params) -> bool:
        """校验支付宝异步回调签名（RSA2）。"""
        with self._lock:
            ok = self.client().verify_notify(params)
        audit.record("ALIPAY", category="pay_notify_verified" if ok
                     else "pay_notify_rejected")
        return ok

    # ---- 账单 ----
    def monthly_report(self, month: str = "",
                       use_cache: bool = True) -> MonthlyReport:
        """month 形如 2026-10；留空表示上一个自然月（当月账单尚未生成）。"""
        if not month:
            month = _previous_month()
        with self._lock:
            if use_cache:
                hit = self._cache.get(month)
                if hit and hit[0] > time.time():
                    return hit[1]
            report = self._fetch_month(month)
            self._cache[month] = (time.time() + _REPORT_CACHE_TTL, report)
            audit.record("ALIPAY", category="bill_fetched")
            return report

    def _fetch_month(self, month: str) -> MonthlyReport:
        bill_type = getattr(self.settings, "alipay_bill_type", "signcustomer") or "signcustomer"
        client = self.client()
        token = self._access_token()
        today = date.today()
        if month == today.strftime("%Y-%m"):
            end = today - timedelta(days=1)
            start = today.replace(day=1)
            if end < start:
                return MonthlyReport(month=month)
            reports = []
            cur = start
            while cur <= end:
                reports.append(self._fetch_one(client, bill_type,
                                               cur.isoformat(), token, month))
                cur += timedelta(days=1)
                time.sleep(0.2)  # 温和限速，避免触发风控
            return merge_reports(reports, month)
        return self._fetch_one(client, bill_type, month, token, month)

    @staticmethod
    def _fetch_one(client: AlipayClient, bill_type: str, bill_date: str,
                   token: str, month: str) -> MonthlyReport:
        url = client.bill_download_url(bill_type, bill_date, token)
        records = enrich_records(parse_bill_bytes(client.download_bill(url)),
                                 "api", "支付宝 API")
        rep = report_from_records(records, month)
        if bill_date.count("-") == 2:
            rep.days.append(bill_date)
        return rep

    def advice(self, report: MonthlyReport, balance: dict,
               previous: MonthlyReport | None = None) -> list[Advice]:
        return build_advice(report, balance, previous)

    def previous_report(self, month: str) -> MonthlyReport:
        return self.monthly_report(_shift_month(month, -1))


def _mask_id(value: str) -> str:
    """用户号脱敏：只留头尾各 2 位。"""
    if not value:
        return ""
    if len(value) <= 6:
        return "已脱敏"
    return f"{value[:2]}****{value[-2:]}"


def _previous_month(today: date | None = None) -> str:
    today = today or date.today()
    first = today.replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def _shift_month(month: str, delta: int) -> str:
    year, mon = (int(x) for x in month.split("-"))
    total = year * 12 + (mon - 1) + delta
    return f"{total // 12:04d}-{total % 12 + 1:02d}"
