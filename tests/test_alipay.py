# -*- coding: utf-8 -*-
"""支付宝接入回归测试（全部离线，不访问真实网关）。

覆盖：RSA2 签名/验签、授权 URL、网关错误解析、账单解析与统计、
建议规则、凭据加密落盘、令牌过期续期。
"""
import base64
import io
import json
import os
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402

from dandanzhushou.alipay import (AlipayClient, AlipayConfig,  # noqa: E402
                                  AlipayError, AlipayService,
                                  build_advice, merge_reports,
                                  parse_bill_bytes, parse_bill_text,
                                  report_from_records)
from dandanzhushou.alipay import client as client_mod  # noqa: E402
from dandanzhushou.alipay import service as service_mod  # noqa: E402
from dandanzhushou.alipay.bills import BillRecord, decode_bill  # noqa: E402
from dandanzhushou.config import Settings  # noqa: E402


def _keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return priv_pem, pub_pem


# ---------------------------------------------------------------------------
# 签名与验证
# ---------------------------------------------------------------------------
def test_sign_and_verify_roundtrip():
    priv, pub = _keypair()
    params = {"app_id": "2021000000000001", "method": "alipay.fund.account.query",
              "biz_content": '{"a":1}', "charset": "utf-8", "empty": ""}
    signature = client_mod.sign(params, priv)
    signed = dict(params, sign=signature, sign_type="RSA2")
    assert client_mod.verify(signed, pub) is True
    # 篡改任一字段即验签失败
    assert client_mod.verify(dict(signed, app_id="tampered"), pub) is False


def test_sign_content_excludes_sign_and_empty_values():
    content = client_mod.build_sign_content(
        {"b": "2", "a": "1", "sign": "x", "skip": ""})
    assert content == "a=1&b=2"


def test_invalid_private_key_raises_readable_error():
    with pytest.raises(AlipayError, match="私钥"):
        client_mod.load_private_key("not-a-key")


def test_authorize_url_contains_required_params():
    cfg = AlipayConfig(app_id="2021000000000001", private_key="x",
                       redirect_uri="http://127.0.0.1:8765/alipay/callback")
    url = AlipayClient(cfg).authorize_url("abc")
    assert "app_id=2021000000000001" in url
    assert "scope=auth_user" in url
    assert "state=abc" in url
    assert "alipaydev" in url  # 默认沙箱


# ---------------------------------------------------------------------------
# 网关响应
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, text: str) -> None:
        self._text = text

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._text.encode("utf-8")


def test_gateway_error_response_becomes_alipay_error(monkeypatch):
    body = json.dumps({"error_response": {"code": "40004",
                                           "msg": "Business Failed",
                                           "sub_code": "isv.invalid-app-id",
                                           "sub_msg": "无效的AppID参数"}})

    def _fake(req, timeout=None):
        return _FakeResp(body)

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", _fake)
    priv, _ = _keypair()
    c = AlipayClient(AlipayConfig(app_id="1", private_key=priv))
    with pytest.raises(AlipayError, match="无效的AppID参数") as ei:
        c.call("alipay.fund.account.query", {})
    assert ei.value.sub_code == "isv.invalid-app-id"


def test_gateway_success_payload_returned(monkeypatch):
    body = json.dumps({"alipay_fund_account_query_response": {
        "code": "10000", "msg": "Success",
        "available_amount": "26.45", "freeze_amount": "0.00"}})

    monkeypatch.setattr(client_mod.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeResp(body))
    priv, _ = _keypair()
    c = AlipayClient(AlipayConfig(app_id="1", private_key=priv))
    assert c.query_balance()["available_amount"] == "26.45"


def test_response_signature_mismatch_is_rejected(monkeypatch):
    priv, pub = _keypair()
    body = json.dumps({"alipay_fund_account_query_response": {
        "code": "10000", "available_amount": "1.00", "sign": "AAAA"}})
    monkeypatch.setattr(client_mod.urllib.request, "urlopen",
                        lambda req, timeout=None: _FakeResp(body))
    c = AlipayClient(AlipayConfig(app_id="1", private_key=priv,
                                  alipay_public_key=pub))
    with pytest.raises(AlipayError, match="验签"):
        c.query_balance()


# ---------------------------------------------------------------------------
# 账单解析
# ---------------------------------------------------------------------------
_PERSONAL_CSV = """支付宝个人账单明细
起始日期:[2026-10-01 00:00:00]    终止日期:[2026-10-31 23:59:59]
交易时间,交易分类,交易对方,对方账号,商品说明,收/支,金额,收/付款方式,交易状态,交易订单号,商家订单号,备注
2026-10-03 12:00:00,餐饮美食,某餐厅,,午餐,支出,35.00,余额宝,交易成功,T1,M1,
2026-10-08 09:10:00,交通出行,某出行,,打车,支出,18.50,花呗,交易成功,T2,M2,
2026-10-12 20:00:00,餐饮美食,某火锅,,晚餐,支出,120.00,余额宝,交易成功,T3,M3,
2026-10-15 10:00:00,转账,朋友,,收到红包,收入,200.00,余额,交易成功,T4,M4,
2026-10-20 11:00:00,购物,某商城,,退货,支出,50.00,余额宝,交易关闭,T5,M5,
"""

_MERCHANT_CSV = """支付宝交易记录明细查询
#支付宝交易号,商户订单号,业务类型,商品名称,创建时间,完成时间,对方账户,订单金额,商家实收,退款金额
2026100122001,ORDER1,交易,商品A,2026-10-01 10:00:00,2026-10-01 10:00:05,buyer1,88.00,86.00,0.00
2026100222002,ORDER2,交易,商品B,2026-10-02 10:00:00,2026-10-02 10:00:05,buyer2,50.00,0.00,50.00
"""


def test_parse_personal_bill_and_stats():
    records = parse_bill_text(_PERSONAL_CSV)
    assert len(records) == 4  # 交易关闭的那笔被剔除
    report = report_from_records(records, "2026-10")
    assert report.total_expense == pytest.approx(173.50)  # 35 + 18.5 + 120
    assert report.total_income == pytest.approx(200.00)
    assert report.by_category[0] == ("餐饮美食", 155.00)
    assert report.net == pytest.approx(26.50)


def test_parse_merchant_bill_income_and_refund():
    records = parse_bill_text(_MERCHANT_CSV)
    report = report_from_records(records, "2026-10")
    assert report.total_income == pytest.approx(86.00)
    assert report.total_expense == pytest.approx(50.00)


def test_decode_zip_gbk_bill():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("detail.csv", _PERSONAL_CSV.encode("gb18030"))
    data = buf.getvalue()
    text = decode_bill(data)
    assert "餐饮美食" in text
    assert len(parse_bill_bytes(data)) == 4


def test_merge_daily_reports():
    a = report_from_records([BillRecord(category="餐饮", direction="支出",
                                        amount=10.0)]) 
    b = report_from_records([BillRecord(category="餐饮", direction="支出",
                                        amount=5.0),
                             BillRecord(category="交通", direction="支出",
                                        amount=2.0)])
    merged = merge_reports([a, b], "2026-10")
    assert merged.total_expense == pytest.approx(17.0)
    assert dict(merged.by_category) == {"餐饮": 15.0, "交通": 2.0}


# ---------------------------------------------------------------------------
# 建议
# ---------------------------------------------------------------------------
def _report(expense=1000.0, income=2000.0, cats=(("餐饮", 600.0), ("交通", 400.0))):
    return report_from_records([
        BillRecord(category=name, direction="支出", amount=amount,
                   time="2026-10-01 12:00:00", counterparty="商家")
        for name, amount in cats
    ] + ([BillRecord(category="工资", direction="收入", amount=income)]
         if income else []))


def test_advice_flags_overspending_and_saving_rate():
    items = build_advice(_report(2500, 1000, (("餐饮", 2000.0), ("交通", 500.0))),
                         {"available_amount": 300, "freeze_amount": 0})
    kinds = {a.kind for a in items}
    assert "储蓄规划" in kinds and "支出调整" in kinds
    assert any(a.level == "risk" for a in items)


def test_advice_suggests_cut_when_one_category_dominates():
    items = build_advice(_report(1000, 2000, (("餐饮", 800.0), ("交通", 200.0))),
                         {"available_amount": 6000, "freeze_amount": 0})
    top = next(a for a in items if a.title.startswith("「餐饮」"))
    assert "640.00" in top.detail  # 800 × 0.8


def test_advice_without_bill_data_returns_hint():
    items = build_advice(report_from_records([], ""), {"available_amount": 0})
    assert len(items) == 1 and items[0].title == "暂无可用账单数据"


# ---------------------------------------------------------------------------
# 服务层：加密存储与令牌续期
# ---------------------------------------------------------------------------
@pytest.fixture()
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ALIPAY_SECRET_FILE",
                        tmp_path / "alipay_secrets.enc")
    settings = Settings()
    settings.alipay_app_id = "2021000000000001"
    return AlipayService(settings)


def test_credentials_are_encrypted_at_rest(service, tmp_path):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    path = tmp_path / "alipay_secrets.enc"
    raw = path.read_bytes()
    assert raw
    assert b"BEGIN PRIVATE KEY" not in raw  # 明文私钥绝不出现在磁盘
    with pytest.raises(Exception):
        path.read_bytes().decode("utf-8")


def test_authorization_stores_tokens_encrypted(service, tmp_path, monkeypatch):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    monkeypatch.setattr(AlipayClient, "exchange_code",
                        lambda self, code: {"access_token": "TOKEN-XYZ",
                                            "refresh_token": "REFRESH-XYZ",
                                            "user_id": "2088", "expires_in": "3600"})
    assert service.is_authorized() is False
    assert service.complete_authorization("code") == "2088"
    assert service.is_authorized() is True
    assert service.authorized_user() == "2088"
    raw = (tmp_path / "alipay_secrets.enc").read_bytes()
    assert b"TOKEN-XYZ" not in raw


def test_expired_token_triggers_refresh(service, tmp_path, monkeypatch):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    secrets = service_mod._load_secrets()
    secrets.update({"access_token": "OLD", "refresh_token": "R1",
                    "expires_at": 0, "user_id": "2088"})
    service_mod._save_secrets(secrets)
    calls = []

    monkeypatch.setattr(AlipayClient, "refresh_access_token",
                        lambda self, rt: (calls.append(rt), {
                            "access_token": "NEW", "refresh_token": "R2",
                            "expires_in": "3600"})[1])
    assert service._access_token() == "NEW"
    assert calls == ["R1"]
    assert service_mod._load_secrets()["access_token"] == "NEW"


def test_balance_parses_string_amounts(service, monkeypatch):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    secrets = service_mod._load_secrets()
    secrets.update({"access_token": "T", "expires_at": 10_000_000_000})
    service_mod._save_secrets(secrets)
    monkeypatch.setattr(AlipayClient, "query_balance",
                        lambda self, token="": {"available_amount": "26.45",
                                                "freeze_amount": "3.00"})
    result = service.balance()
    assert result["available_amount"] == pytest.approx(26.45)
    assert result["freeze_amount"] == pytest.approx(3.0)


def test_missing_appid_raises_readable_error(tmp_path):
    settings = Settings()
    svc = AlipayService(settings)
    with pytest.raises(AlipayError, match="接入向导"):
        svc.config()


# ---------------------------------------------------------------------------
# 发布方预置凭据（普通用户零配置一键接入）
# ---------------------------------------------------------------------------
def test_preset_credentials_used_when_no_custom(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ALIPAY_SECRET_FILE",
                        tmp_path / "alipay_secrets.enc")
    preset = tmp_path / "alipay_preset.json"
    priv, pub = _keypair()
    preset.write_text(json.dumps({
        "app_id": "2021000122600001",
        "private_key": priv,
        "alipay_public_key": pub,
        "gateway": "https://openapi.alipaydev.com/gateway.do",
    }), encoding="utf-8")
    monkeypatch.setattr(service_mod, "_preset_path", lambda: preset)
    svc = AlipayService(Settings())
    assert svc.credentials_source() == "preset"
    assert svc.has_credentials() is True
    cfg = svc.config()
    assert cfg.app_id == "2021000122600001"
    assert cfg.sandbox is True


def test_custom_credentials_override_preset(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ALIPAY_SECRET_FILE",
                        tmp_path / "alipay_secrets.enc")
    preset = tmp_path / "alipay_preset.json"
    preset.write_text(json.dumps({
        "app_id": "2021000122600001", "private_key": "x"}), encoding="utf-8")
    monkeypatch.setattr(service_mod, "_preset_path", lambda: preset)
    settings = Settings()
    svc = AlipayService(settings)
    priv, _ = _keypair()
    svc.save_credentials("2021000000000002", priv, "")
    assert svc.credentials_source() == "custom"
    assert svc.config().app_id == "2021000000000002"


def test_load_preset_missing_or_invalid(tmp_path, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(service_mod, "_preset_path", lambda: missing)
    assert service_mod.load_preset() == {}
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"app_id": "1"}), encoding="utf-8")  # 缺私钥
    monkeypatch.setattr(service_mod, "_preset_path", lambda: bad)
    assert service_mod.load_preset() == {}


# ---------------------------------------------------------------------------
# 一键接入：本地回调服务
# ---------------------------------------------------------------------------
def test_oauth_callback_captures_code_and_state():
    import socket
    import urllib.request

    from dandanzhushou.alipay.oauth_callback import OAuthCallbackServer

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    srv = OAuthCallbackServer(f"http://127.0.0.1:{port}/alipay/callback")
    srv.start()
    try:
        url = (f"http://127.0.0.1:{port}/alipay/callback"
               f"?auth_code=CODE1&state=S1")
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.status == 200
            assert "授权成功" in resp.read().decode("utf-8")
        assert srv.wait(timeout=5) == ("CODE1", "S1")
    finally:
        srv.stop()


def test_oauth_callback_rejects_non_loopback_host():
    from dandanzhushou.alipay.oauth_callback import OAuthCallbackServer

    with pytest.raises(AlipayError, match="本机"):
        OAuthCallbackServer("https://example.com/callback")
