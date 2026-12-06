# -*- coding: utf-8 -*-
"""支付宝支付 ↔ 账单整合测试（全部离线，不访问真实网关）。

覆盖：
- trade_page_pay：收银台 URL 生成与 RSA2 签名、签名前参数校验（金额/订单号/标题）
- trade_query：入参校验与 biz 组装
- verify_notify：异步回调验签（通过 / 篡改拒绝 / 缺 sign 拒绝 / 未配置公钥拒绝）
- 服务层：create_page_pay 签名URL、query_trade 买家信息脱敏、verify_pay_notify
- 桥接层：Bearer 鉴权、pay/create、pay/query、pay/notify（success / failure）

签名要点：请求签名的待签名串包含 sign_type（仅剔除 sign）；异步回调验签
则同时剔除 sign 与 sign_type。两种内容规则不同，测试分别模拟。
"""
from __future__ import annotations

import base64
import json
import os
import urllib.parse

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from dandanzhushou.ai.engine import AIEngine  # noqa: E402
from dandanzhushou.alipay import client as client_mod  # noqa: E402
from dandanzhushou.alipay import service as service_mod  # noqa: E402
from dandanzhushou.alipay.client import (AlipayClient, AlipayConfig,  # noqa: E402
                                         AlipayError)
from dandanzhushou.alipay.service import AlipayService  # noqa: E402
from dandanzhushou.api_server import ApiServer  # noqa: E402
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


def _client(priv: str, pub: str = "") -> AlipayClient:
    return AlipayClient(AlipayConfig(app_id="2021000000000001",
                                     private_key=priv, alipay_public_key=pub))


def _verify_request(params: dict, pub_pem: str) -> bool:
    """按「请求签名」规则验签：剔除 sign，但 sign_type 参与签名内容。"""
    content = client_mod.build_sign_content(params, drop=("sign",))
    key = client_mod.load_public_key(pub_pem)
    try:
        key.verify(base64.b64decode(params["sign"]), content.encode("utf-8"),
                   padding.PKCS1v15(), hashes.SHA256())
        return True
    except Exception:  # noqa: BLE001
        return False


def _sign_notify(params: dict, priv_pem: str) -> str:
    """按「异步回调」规则生成签名：剔除 sign 与 sign_type 后拼接签名。"""
    content = client_mod.build_sign_content(params, drop=("sign", "sign_type"))
    key = client_mod.load_private_key(priv_pem)
    sig = key.sign(content.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode("ascii")


def _signed_notify(priv: str, **extra) -> dict:
    """模拟支付宝服务器发出的已签名异步回调参数。"""
    params = {
        "app_id": "2021000000000001",
        "out_trade_no": "ORDER-1",
        "trade_no": "2026110822001000001",
        "trade_status": "TRADE_SUCCESS",
        "total_amount": "12.34",
        "gmt_payment": "2026-11-08 10:00:00",
        "sign_type": "RSA2",
    }
    params.update(extra)
    params["sign"] = _sign_notify(params, priv)
    return params


def _query_params(url: str) -> dict:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


# ---------------------------------------------------------------------------
# trade_page_pay：URL 生成与签名
# ---------------------------------------------------------------------------
def test_page_pay_url_is_signed_and_carries_biz():
    priv, pub = _keypair()
    url = _client(priv).trade_page_pay(
        "ORDER-1", "12.34", "测试商品",
        return_url="https://example.com/back",
        notify_url="https://example.com/notify")
    assert url.startswith("https://openapi.alipaydev.com/gateway.do?")
    params = _query_params(url)
    assert params["method"] == "alipay.trade.page.pay"
    assert params["app_id"] == "2021000000000001"
    assert params["return_url"] == "https://example.com/back"
    assert params["notify_url"] == "https://example.com/notify"
    biz = json.loads(params["biz_content"])
    assert biz == {
        "out_trade_no": "ORDER-1",
        "product_code": "FAST_INSTANT_TRADE_PAY",
        "total_amount": "12.34",
        "subject": "测试商品",
        "timeout_express": "15m",
    }
    # 请求签名可用应用公钥验出；篡改 biz 后验签失败
    assert _verify_request(params, pub) is True
    tampered = dict(params)
    tampered["biz_content"] = params["biz_content"].replace("12.34", "99.99")
    assert _verify_request(tampered, pub) is False


def test_page_pay_omits_empty_urls():
    priv, _ = _keypair()
    url = _client(priv).trade_page_pay("ORDER-2", "0.01", "商品")
    params = _query_params(url)
    assert "return_url" not in params
    assert "notify_url" not in params
    assert json.loads(params["biz_content"])["timeout_express"] == "15m"


@pytest.mark.parametrize("amount", [
    "", "abc", "1.234", "-1", "1,000", "0", "0.001",
    "100000000.01", "100000001", "1234567890",
])
def test_page_pay_rejects_bad_amount(amount):
    priv, _ = _keypair()
    with pytest.raises(AlipayError, match="金额"):
        _client(priv).trade_page_pay("ORDER-1", amount, "商品")


@pytest.mark.parametrize("order", ["", "has space", "中文订单", "x" * 65, "a/b"])
def test_page_pay_rejects_bad_order(order):
    priv, _ = _keypair()
    with pytest.raises(AlipayError, match="订单号"):
        _client(priv).trade_page_pay(order, "1.00", "商品")


@pytest.mark.parametrize("subject", ["", "   ", "x" * 257])
def test_page_pay_rejects_bad_subject(subject):
    priv, _ = _keypair()
    with pytest.raises(AlipayError, match="标题"):
        _client(priv).trade_page_pay("ORDER-1", "1.00", subject)


# ---------------------------------------------------------------------------
# trade_query
# ---------------------------------------------------------------------------
def test_trade_query_requires_some_id():
    priv, _ = _keypair()
    with pytest.raises(AlipayError, match="商户订单号或支付宝交易号"):
        _client(priv).trade_query()


def test_trade_query_sends_expected_biz(monkeypatch):
    priv, _ = _keypair()
    seen: dict = {}

    def _fake_call(self, method, biz=None, auth_token=""):
        seen.update(method=method, biz=biz)
        return {"code": "10000", "trade_status": "TRADE_SUCCESS"}

    monkeypatch.setattr(AlipayClient, "call", _fake_call)
    result = _client(priv).trade_query(out_trade_no=" ORDER-1 ")
    assert seen["method"] == "alipay.trade.query"
    assert seen["biz"] == {"out_trade_no": "ORDER-1"}
    assert result["trade_status"] == "TRADE_SUCCESS"

    seen.clear()
    _client(priv).trade_query(trade_no="T1")
    assert seen["biz"] == {"trade_no": "T1"}


# ---------------------------------------------------------------------------
# verify_notify
# ---------------------------------------------------------------------------
def test_verify_notify_roundtrip_and_tamper_rejected():
    priv, pub = _keypair()
    client = _client(priv, pub)
    params = _signed_notify(priv)
    assert client.verify_notify(params) is True
    # 篡改任一业务字段即验签失败
    assert client.verify_notify(dict(params, total_amount="99.99")) is False
    # 缺 sign 直接拒绝
    unsigned = {k: v for k, v in params.items() if k != "sign"}
    assert client.verify_notify(unsigned) is False


def test_verify_notify_requires_alipay_public_key():
    priv, _ = _keypair()
    # 支付场景不跳过验签：未配置支付宝公钥一律视为无效回调
    assert _client(priv).verify_notify(_signed_notify(priv)) is False


# ---------------------------------------------------------------------------
# 服务层
# ---------------------------------------------------------------------------
@pytest.fixture()
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ALIPAY_SECRET_FILE",
                        tmp_path / "alipay_secrets.enc")
    settings = Settings()
    settings.alipay_app_id = "2021000000000001"
    return AlipayService(settings)


def test_service_create_page_pay_returns_signed_url(service):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    url = service.create_page_pay("ORDER-9", "8.88", "会员充值",
                                  return_url="https://example.com/back")
    params = _query_params(url)
    assert params["method"] == "alipay.trade.page.pay"
    assert json.loads(params["biz_content"])["out_trade_no"] == "ORDER-9"
    assert _verify_request(params, pub) is True


def test_service_query_trade_masks_buyer(service, monkeypatch):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    payload = {
        "out_trade_no": "ORDER-9", "trade_no": "T20261108",
        "trade_status": "TRADE_SUCCESS", "total_amount": "8.88",
        "receipt_amount": "8.88", "buyer_logon_id": "alice01@example.com",
        "buyer_user_id": "2088102169000001",
        "gmt_payment": "2026-11-08 10:00:00",
        "send_pay_date": "2026-11-08 09:59:00",
    }
    monkeypatch.setattr(AlipayClient, "trade_query",
                        lambda self, o="", t="": payload)
    result = service.query_trade(out_trade_no="ORDER-9")
    assert result["trade_no"] == "T20261108"
    assert result["trade_status"] == "TRADE_SUCCESS"
    assert result["buyer_logon_id"] == "al***@example.com"
    assert result["buyer_user_id"] == "20****01"
    # 完整买家账号不出现在任何返回字段里
    assert "alice01@example.com" not in json.dumps(result, ensure_ascii=False)


def test_service_query_trade_masks_phone_buyer(service, monkeypatch):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    monkeypatch.setattr(AlipayClient, "trade_query", lambda self, o="", t="": {
        "out_trade_no": "ORDER-9", "trade_no": "T1",
        "trade_status": "WAIT_BUYER_PAY", "total_amount": "8.88",
        "buyer_logon_id": "13812345678", "buyer_user_id": "",
    })
    result = service.query_trade(out_trade_no="ORDER-9")
    assert result["buyer_logon_id"] == "138****78"
    assert "13812345678" not in json.dumps(result, ensure_ascii=False)


def test_service_verify_pay_notify(service):
    priv, pub = _keypair()
    service.save_credentials("2021000000000001", priv, pub)
    params = _signed_notify(priv)
    assert service.verify_pay_notify(params) is True
    assert service.verify_pay_notify(dict(params, trade_no="tampered")) is False


# ---------------------------------------------------------------------------
# 桥接层（FastAPI 集成）
# ---------------------------------------------------------------------------
@pytest.fixture()
def bridge_env(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "ALIPAY_SECRET_FILE",
                        tmp_path / "alipay_secrets.enc")
    settings = Settings()
    server = ApiServer(settings, AIEngine(settings))
    client = TestClient(server.app)
    priv, pub = _keypair()
    server._alipay.service().save_credentials(  # noqa: SLF001
        "2021000000000001", priv, pub)
    headers = {"Authorization": f"Bearer {settings.api_token}"}
    try:
        yield client, headers, priv, pub
    finally:
        server.stop()


def test_bridge_pay_endpoints_require_auth(bridge_env):
    client, _, _, _ = bridge_env
    resp = client.post("/api/v1/alipay/pay/create", json={
        "out_trade_no": "ORDER-1", "total_amount": "1.00", "subject": "x"})
    assert resp.status_code == 401
    resp = client.post("/api/v1/alipay/pay/query", json={"out_trade_no": "ORDER-1"})
    assert resp.status_code == 401


def test_bridge_pay_create_validates_input(bridge_env):
    client, headers, _, _ = bridge_env
    resp = client.post("/api/v1/alipay/pay/create", headers=headers, json={
        "out_trade_no": "ORDER-1", "total_amount": "abc", "subject": "商品"})
    assert resp.status_code == 400
    assert "金额" in resp.json()["detail"]


def test_bridge_pay_create_returns_signed_url(bridge_env):
    client, headers, _, pub = bridge_env
    resp = client.post("/api/v1/alipay/pay/create", headers=headers, json={
        "out_trade_no": "ORDER-1", "total_amount": "6.66", "subject": "测试商品",
        "return_url": "https://example.com/back"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["out_trade_no"] == "ORDER-1"
    params = _query_params(body["pay_url"])
    assert json.loads(params["biz_content"])["total_amount"] == "6.66"
    assert _verify_request(params, pub) is True


def test_bridge_pay_query_requires_id(bridge_env):
    client, headers, _, _ = bridge_env
    resp = client.post("/api/v1/alipay/pay/query", headers=headers, json={})
    assert resp.status_code == 400


def test_bridge_pay_query_returns_masked_fields(bridge_env, monkeypatch):
    client, headers, _, _ = bridge_env
    monkeypatch.setattr(AlipayClient, "trade_query", lambda self, o="", t="": {
        "out_trade_no": "ORDER-1", "trade_no": "T20261108",
        "trade_status": "TRADE_SUCCESS", "total_amount": "6.66",
        "receipt_amount": "6.66", "buyer_logon_id": "alice01@example.com",
        "buyer_user_id": "2088102169000001",
        "gmt_payment": "2026-11-08 10:00:00", "send_pay_date": "",
    })
    resp = client.post("/api/v1/alipay/pay/query", headers=headers,
                       json={"out_trade_no": "ORDER-1"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["trade_status"] == "TRADE_SUCCESS"
    assert body["trade_no"] == "T20261108"
    assert body["buyer_logon_id"] == "al***@example.com"
    assert "alice01@example.com" not in json.dumps(body, ensure_ascii=False)


def test_bridge_pay_notify_success_without_bearer(bridge_env):
    client, _, priv, _ = bridge_env
    form = _signed_notify(priv, trade_status="TRADE_SUCCESS")
    resp = client.post("/api/v1/alipay/pay/notify", data=form)
    assert resp.status_code == 200
    assert resp.text == "success"


def test_bridge_pay_notify_trade_finished_also_success(bridge_env):
    client, _, priv, _ = bridge_env
    form = _signed_notify(priv, trade_status="TRADE_FINISHED")
    resp = client.post("/api/v1/alipay/pay/notify", data=form)
    assert resp.text == "success"


def test_bridge_pay_notify_rejects_tampered_sign(bridge_env):
    client, _, priv, _ = bridge_env
    form = _signed_notify(priv)
    form["total_amount"] = "9999.00"  # 签名后篡改金额
    resp = client.post("/api/v1/alipay/pay/notify", data=form)
    assert resp.text == "failure"


def test_bridge_pay_notify_non_success_status_returns_failure(bridge_env):
    client, _, priv, _ = bridge_env
    form = _signed_notify(priv, trade_status="WAIT_BUYER_PAY")
    resp = client.post("/api/v1/alipay/pay/notify", data=form)
    assert resp.text == "failure"
