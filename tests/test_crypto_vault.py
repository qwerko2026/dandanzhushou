# -*- coding: utf-8 -*-
"""加密与凭据库测试。"""
import pytest

from dandanzhushou.security import crypto
from dandanzhushou.security.access import PermissionError_
from dandanzhushou.security.vault import Vault


def test_aes256_gcm_roundtrip():
    for text in ("", "中文密码🔒", "a" * 10000):
        blob = crypto.encrypt(text)
        assert bytes(blob) != text.encode("utf-8") if text else True
        assert crypto.decrypt(blob).decode("utf-8") == text


def test_aes_gcm_tamper_detection():
    blob = bytearray(crypto.encrypt("secret"))
    blob[-1] ^= 0x01  # 篡改 GCM tag
    with pytest.raises(Exception):
        crypto.decrypt(bytes(blob))


def test_nonce_is_random():
    assert crypto.encrypt("x")[:12] != crypto.encrypt("x")[:12]


def test_vault_lifecycle_standard_role():
    Vault("admin").clear()          # 与其他用例共享真实凭据库，先清干净
    vault = Vault("standard")
    with pytest.raises(ValueError):
        vault.add("站点", "user", "pw", "")  # 用途必填
    e = vault.add("公司OA", "zhangsan", "p@ss", "仅用于OA自动登录")
    assert e.site == "公司OA"

    entries = vault.list_entries()
    assert len(entries) == 1

    vault.update(e.id, secret="newpw")
    assert vault._load()[0].secret == "newpw"

    # 标准用户不能导出/清空，也不能删除（不可逆操作收归管理员）
    with pytest.raises(PermissionError_):
        vault.export_encrypted("v.dat")
    with pytest.raises(PermissionError_):
        vault.clear()
    with pytest.raises(PermissionError_):
        vault.delete(e.id)
    assert len(vault.list_entries()) == 1   # 越权被拦后数据仍在

    Vault("admin").delete(e.id)
    assert vault.list_entries() == []


def test_vault_admin_export_and_reference(tmp_path):
    vault = Vault("admin")
    vault.clear()
    vault.add("HR系统", "lisi", "topsecret", "工资查询")
    out = tmp_path / "v.dat"
    n = vault.export_encrypted(str(out))
    assert n == 1
    raw = out.read_bytes()
    assert b"topsecret" not in raw  # 磁盘上不得出现明文

    assert vault.resolve_reference("${HR系统:username}") == "lisi"
    assert vault.resolve_reference("${HR系统:secret}") == "topsecret"
    assert vault.resolve_reference("普通文本") == "普通文本"
    # 引用书写时带空格也能命中（站点名 strip 归一化）
    assert vault.resolve_reference("${ HR系统 :secret}") == "topsecret"
    with pytest.raises(KeyError):
        vault.resolve_reference("${不存在:secret}")
    vault.clear()
    assert vault.list_entries() == []


# ---------------------------------------------------------------------------
# 2026-10-20 修复回归：并发安全、原子写、删除校验、站点名归一化
# ---------------------------------------------------------------------------
def test_vault_delete_missing_raises():
    vault = Vault("admin")
    with pytest.raises(KeyError):
        vault.delete("nonexistent-id")


def test_vault_rejects_site_with_reference_chars():
    """站点名会嵌入 ${站点:secret} 引用语法，含 ":" / "}" 永远无法被引用。"""
    vault = Vault("standard")
    with pytest.raises(ValueError):
        vault.add("公司:OA", "u", "p", "用途")
    with pytest.raises(ValueError):
        vault.add("公司}OA", "u", "p", "用途")


def test_vault_update_dedup_and_site_validation():
    Vault("admin").clear()
    vault = Vault("standard")
    e1 = vault.add("OA", "u1", "p1", "用途")
    e2 = vault.add("OA", "u2", "p2", "用途")
    try:
        # update 改成已存在的 (site, username) 组合必须拒绝
        with pytest.raises(ValueError):
            vault.update(e2.id, username="u1")
        with pytest.raises(ValueError):
            vault.update(e2.id, site="含:冒号")
        vault.update(e2.id, username="u3")
        assert {e.username for e in vault.list_entries()} == {"u1", "u3"}
    finally:
        admin = Vault("admin")
        for eid in (e1.id, e2.id):
            try:
                admin.delete(eid)
            except KeyError:
                pass


def test_vault_concurrent_add_no_lost_update():
    """引擎线程与 UI 线程并发写凭据库不得互相覆盖丢数据。"""
    import threading
    vault = Vault("standard")
    barrier = threading.Barrier(8)

    def worker(i: int) -> None:
        barrier.wait()
        vault.add(f"并发站点{i}", "u", "p", "用途")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    added = [e for e in vault.list_entries() if e.site.startswith("并发站点")]
    assert len(added) == 8
    admin = Vault("admin")
    for e in added:
        admin.delete(e.id)


def test_vault_save_atomic_no_tmp_leftover():
    """写入走临时文件 + os.replace，完成后不得残留 .tmp。"""
    from dandanzhushou.config import VAULT_FILE
    vault = Vault("standard")
    e = vault.add("原子写站点", "u", "p", "用途")
    try:
        assert not VAULT_FILE.with_name(VAULT_FILE.name + ".tmp").exists()
        assert VAULT_FILE.exists()
    finally:
        Vault("admin").delete(e.id)


def test_key_load_threadsafe_same_key():
    """多线程并发首次取主密钥必须拿到同一把（防双钥覆盖竞态）。"""
    import threading
    results: list[bytes] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        results.append(crypto.load_or_create_key())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 8
    assert all(r == results[0] for r in results)
