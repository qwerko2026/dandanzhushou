# -*- coding: utf-8 -*-
"""本地 API 服务器 TLS 证书管理。

默认仅监听 127.0.0.1。启用 HTTPS 时自动生成自签证书（CN=localhost，
SAN 含 127.0.0.1），服务端强制 TLS 1.3；客户端可选择信任该证书或通过
API Token 认证（SDK 默认校验证书，可显式指定 CA）。
"""
from __future__ import annotations

import datetime
import ipaddress
import os
import ssl

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from dandanzhushou.config import CERT_DIR

CERT_FILE = CERT_DIR / "localhost.crt"
KEY_FILE_PEM = CERT_DIR / "localhost.key"


def ensure_self_signed_cert() -> tuple[str, str]:
    """不存在则生成 ECDSA P-256 自签证书（1 年有效）。"""
    if CERT_FILE.exists() and KEY_FILE_PEM.exists():
        return str(CERT_FILE), str(KEY_FILE_PEM)

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "localhost"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "蛋蛋助手 Local"),
    ])
    now = datetime.datetime.utcnow()
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=366))
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                x509.IPAddress(ipaddress.ip_address("::1")),
            ]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    CERT_FILE.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    KEY_FILE_PEM.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    # 明文 TLS 私钥只允许属主读写（与 crypto 主密钥同待遇）
    os.chmod(KEY_FILE_PEM, 0o600)
    return str(CERT_FILE), str(KEY_FILE_PEM)


def build_tls13_ssl_context() -> ssl.SSLContext:
    """构建仅允许 TLS 1.3 的服务端上下文。"""
    crt, key = ensure_self_signed_cert()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(crt, key)
    return ctx
