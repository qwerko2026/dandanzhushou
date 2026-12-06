# -*- coding: utf-8 -*-
"""个人敏感信息凭据库。

最小必要原则：
- 每条凭据仅包含：站点标识、用户名、加密口令、用途说明、创建时间；
- 全部字段经 AES-256-GCM 加密后落盘；
- 仅用于「自动填表」这一用户明确要求的场景；
- 提供导出（仍为加密文件）与一键清除；
- 读取/导出均写审计日志（不含内容）。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, asdict

from dandanzhushou.config import VAULT_FILE
from dandanzhushou.security import access, audit, crypto

# 引擎工作线程与 UI 主线程共享同一个 Vault 实例：read-modify-write 必须互斥，
# 否则并发新增/删除会互相覆盖丢数据。RLock 允许方法间嵌套（export 内部再 _load）。
_LOCK = threading.RLock()


def _atomic_write(path, data: bytes) -> None:
    """先写临时文件再原子替换：写盘中途被杀也不会留下截断的损坏密文。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@dataclass
class VaultEntry:
    id: str
    site: str           # 站点标识，如「某办公系统」，任务中用 ${某办公系统:username} 引用
    username: str
    secret: str         # 明文密码（仅内存中短暂存在）
    purpose: str        # 用途（必须告知用户）
    created_at: float


class Vault:
    """凭据库：磁盘上始终为 AES-256-GCM 密文。"""

    def __init__(self, role: str = "standard") -> None:
        self.role = role

    # ---- 内部序列化 ----
    def _load(self) -> list[VaultEntry]:
        if not VAULT_FILE.exists():
            return []
        raw = VAULT_FILE.read_bytes()
        if not raw:
            return []
        data = json.loads(crypto.decrypt(raw).decode("utf-8"))
        return [VaultEntry(**item) for item in data.get("entries", [])]

    def _save(self, entries: list[VaultEntry]) -> None:
        payload = {"version": 1, "updated_at": time.time(),
                   "entries": [asdict(e) for e in entries]}
        _atomic_write(VAULT_FILE,
                      crypto.encrypt(json.dumps(payload, ensure_ascii=False)))

    # ---- 对外 API ----
    def list_entries(self) -> list[VaultEntry]:
        access.require(self.role, "vault.read")
        with _LOCK:
            entries = self._load()
        audit.record("VAULT_ACCESS", category="list")
        return entries

    def add(self, site: str, username: str, secret: str, purpose: str) -> VaultEntry:
        access.require(self.role, "vault.write")
        site, username, purpose = site.strip(), username.strip(), purpose.strip()
        if not site or not username or not secret:
            raise ValueError("站点、用户名、口令均不能为空")
        if not purpose:
            raise ValueError("请填写用途说明（最小必要原则：需明确告知数据用途）")
        # 站点名会嵌入 ${站点:secret} 引用语法，含 ":" 或 "}" 的名字永远无法被引用
        if ":" in site or "}" in site:
            raise ValueError("站点标识不能包含冒号或右花括号（会影响 ${站点:secret} 引用）")
        with _LOCK:
            entries = self._load()
            if any(e.site == site and e.username == username for e in entries):
                raise ValueError("该站点下已存在相同用户名的凭据，请直接编辑")
            entry = VaultEntry(uuid.uuid4().hex[:10], site, username, secret,
                               purpose, time.time())
            entries.append(entry)
            self._save(entries)
        audit.record("VAULT_ADD", ref_digest=audit.digest(site))
        return entry

    def update(self, entry_id: str, *, site: str | None = None,
               username: str | None = None, secret: str | None = None,
               purpose: str | None = None) -> None:
        access.require(self.role, "vault.write")
        with _LOCK:
            entries = self._load()
            for e in entries:
                if e.id == entry_id:
                    new_site = site.strip() if site is not None else e.site
                    new_username = (username.strip()
                                    if username is not None else e.username)
                    if not new_site or not new_username:
                        raise ValueError("站点、用户名不能为空")
                    if ":" in new_site or "}" in new_site:
                        raise ValueError("站点标识不能包含冒号或右花括号"
                                         "（会影响 ${站点:secret} 引用）")
                    if any(x.id != entry_id and x.site == new_site
                           and x.username == new_username for x in entries):
                        raise ValueError("该站点下已存在相同用户名的凭据")
                    e.site = new_site
                    e.username = new_username
                    if secret:
                        e.secret = secret
                    if purpose is not None:
                        e.purpose = purpose.strip()
                    self._save(entries)
                    audit.record("VAULT_UPDATE", ref_digest=audit.digest(e.site))
                    return
        raise KeyError("凭据不存在")

    def delete(self, entry_id: str) -> None:
        # 不可逆操作：仅管理员（standard 越权时由 require 审计并拒绝）
        access.require(self.role, "vault.delete")
        with _LOCK:
            entries = self._load()
            remaining = [e for e in entries if e.id != entry_id]
            if len(remaining) == len(entries):
                raise KeyError("凭据不存在")
            self._save(remaining)
        audit.record("VAULT_DELETE", extra={"role": self.role})

    def resolve_reference(self, text: str) -> str:
        """解析 ${站点:username}/${站点:secret} 引用（仅任务执行时短暂解密）。"""
        if "${" not in text:
            return text
        entries = self._load()

        def repl(m):
            # 引用里的站点名按书写原样捕获，可能与库内存储的 strip 版本差空格
            site = m.group(1).strip()
            field = m.group(2)
            for e in entries:
                if e.site == site:
                    audit.record("VAULT_ACCESS", category=f"ref_{field}",
                                 ref_digest=audit.digest(site))
                    return e.username if field == "username" else e.secret
            raise KeyError(f"凭据库中找不到站点：{site}")

        import re
        return re.sub(r"\$\{([^:}]+):(username|secret)\}", repl, text)

    def export_encrypted(self, out_path: str) -> int:
        """导出：直接导出密文文件（任何时候都不导出明文）。"""
        access.require(self.role, "vault.export")
        if not VAULT_FILE.exists():
            return 0
        import shutil
        shutil.copyfile(VAULT_FILE, out_path)
        count = len(self._load())
        audit.record("VAULT_EXPORT", extra={"success": True})
        return count

    def clear(self) -> None:
        """一键清除全部个人信息。"""
        access.require(self.role, "vault.clear")
        with _LOCK:
            if VAULT_FILE.exists():
                _atomic_write(VAULT_FILE, b"")
        audit.record("VAULT_CLEAR")
