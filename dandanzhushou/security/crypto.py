# -*- coding: utf-8 -*-
"""AES-256-GCM 对称加密与主密钥保护。

- 数据加密：AES-256-GCM（256 位密钥、认证加密，防篡改）。
- 主密钥保护：
  * Windows：使用 DPAPI (CryptProtectData) 绑定当前 Windows 用户，
    其他用户/其他机器无法解密，符合零配置要求；
  * macOS/Linux：32 字节随机密钥写入仅当前用户可读写 (0600) 的文件。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import stat
import sys
import threading

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from dandanzhushou.config import KEY_FILE

_KEY_CACHE: bytes | None = None
# 首次创建主密钥存在 check-then-create 竞态：两个线程同时首次调用会各自
# 生成一把密钥并互相覆盖落盘，先返回者用旧钥加密的数据从此永久无法解密。
# 生成/加载/写入整段必须持锁。
_KEY_LOCK = threading.Lock()
_NONCE_SIZE = 12  # GCM 推荐 96 位 nonce


# ---------------------------------------------------------------------------
# 主密钥
# ---------------------------------------------------------------------------
class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _make_blob(data: bytes) -> tuple[DATA_BLOB, object]:
    # 必须保留 buffer 引用，防止调用期间被 GC
    buf = ctypes.create_string_buffer(data, len(data))
    return DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _protect_windows(blob: bytes) -> bytes:
    in_blob, _keep = _make_blob(blob)
    out_blob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob), "DandanZhushou-MasterKey", None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def _unprotect_windows(blob: bytes) -> bytes:
    in_blob, _keep = _make_blob(blob)
    out_blob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out_blob.pbData)


def load_or_create_key() -> bytes:
    """返回 32 字节 AES 主密钥（首次调用自动创建并保护存储）。"""
    global _KEY_CACHE
    with _KEY_LOCK:
        if _KEY_CACHE is not None:
            return _KEY_CACHE

        if KEY_FILE.exists():
            protected = KEY_FILE.read_bytes()
            if sys.platform == "win32":
                _KEY_CACHE = _unprotect_windows(protected)
            else:
                _KEY_CACHE = protected
        else:
            raw = AESGCM.generate_key(bit_length=256)
            if sys.platform == "win32":
                KEY_FILE.write_bytes(_protect_windows(raw))
            else:
                KEY_FILE.write_bytes(raw)
                os.chmod(KEY_FILE, stat.S_IRUSR | stat.S_IWUSR)
            _KEY_CACHE = raw
        if len(_KEY_CACHE) != 32:
            raise ValueError("主密钥长度异常，数据可能已损坏")
        return _KEY_CACHE


# ---------------------------------------------------------------------------
# AES-256-GCM
# ---------------------------------------------------------------------------
def encrypt(plaintext: bytes | str, associated_data: bytes | None = None) -> bytes:
    """加密，输出 nonce(12) || ciphertext。"""
    key = load_or_create_key()
    aes = AESGCM(key)
    nonce = os.urandom(_NONCE_SIZE)
    if isinstance(plaintext, str):
        plaintext = plaintext.encode("utf-8")
    ct = aes.encrypt(nonce, plaintext, associated_data)
    return nonce + ct


def decrypt(blob: bytes, associated_data: bytes | None = None) -> bytes:
    """解密 encrypt() 的输出；篡改/错误密钥都会抛异常。"""
    key = load_or_create_key()
    aes = AESGCM(key)
    nonce, ct = blob[:_NONCE_SIZE], blob[_NONCE_SIZE:]
    return aes.decrypt(nonce, ct, associated_data)


def encrypted_equal(plaintext: str, blob: bytes) -> bool:
    """用于比对（GCM 不可直接比对密文，解密后常量时间比较）。"""
    import hmac

    try:
        return hmac.compare_digest(decrypt(blob), plaintext.encode("utf-8"))
    except Exception:
        return False
