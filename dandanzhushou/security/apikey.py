# -*- coding: utf-8 -*-
"""外部 AI API 密钥的加密存储。

settings.json 为明文文件，禁止写入 API Key。密钥统一用与凭据库相同的
AES-256-GCM 主密钥加密后单独存放于 ai_remote.key；读取/写入均留审计。
"""
from __future__ import annotations

from dandanzhushou.config import REMOTE_KEY_FILE
from dandanzhushou.security import audit, crypto


def save_api_key(key: str) -> None:
    """保存（覆盖）外部 AI API 密钥；传空字符串等同于清除。"""
    key = (key or "").strip()
    if key:
        REMOTE_KEY_FILE.write_bytes(crypto.encrypt(key))
    elif REMOTE_KEY_FILE.exists():
        REMOTE_KEY_FILE.unlink()
    audit.record("SETTINGS_CHANGE", category="remote_api_key_saved" if key
                 else "remote_api_key_cleared")


def load_api_key() -> str:
    """读取明文密钥（仅发起外部请求时短暂使用）；未配置返回空串。"""
    if not REMOTE_KEY_FILE.exists():
        return ""
    raw = REMOTE_KEY_FILE.read_bytes()
    if not raw:
        return ""
    try:
        return crypto.decrypt(raw).decode("utf-8")
    except Exception:  # noqa: BLE001 - 密文损坏不应使设置页崩溃
        # 静默返回空串会让用户以为密钥还在：必须留一条审计痕迹
        audit.record("SETTINGS_CHANGE", category="remote_api_key_corrupt")
        return ""


def has_api_key() -> bool:
    return bool(load_api_key())
