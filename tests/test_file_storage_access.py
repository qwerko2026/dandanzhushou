# -*- coding: utf-8 -*-
"""文件自动化、任务存储与权限模型测试。"""
import json
import os

import pytest

from dandanzhushou.core import Step, Task
from dandanzhushou.core.automation import file_ops
from dandanzhushou.core import storage
from dandanzhushou.security import access


# ---------------------------------------------------------------------------
# 文件操作
# ---------------------------------------------------------------------------
def test_copy_move_rename(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    f = src_dir / "a.txt"
    f.write_text("hello", encoding="utf-8")
    dst_dir = tmp_path / "dst"

    copied = file_ops.copy_item(str(f), str(dst_dir))
    assert copied.exists() and f.exists()

    moved = file_ops.move_item(str(f), str(dst_dir))
    assert moved.exists() and not f.exists()

    renamed = file_ops.rename_item(str(copied), "b.txt")
    assert renamed.name == "b.txt"


def test_copy_no_overwrite(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "dst").mkdir()
    (tmp_path / "src" / "a.txt").write_text("1", encoding="utf-8")
    (tmp_path / "dst" / "a.txt").write_text("2", encoding="utf-8")
    target = file_ops.copy_item(str(tmp_path / "src" / "a.txt"),
                                str(tmp_path / "dst"))
    assert target.name == "a (1).txt"  # 不静默覆盖


def test_rename_invalid_name(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        file_ops.rename_item(str(f), "bad/name?.txt")


def test_missing_source(tmp_path):
    with pytest.raises(FileNotFoundError):
        file_ops.copy_item(str(tmp_path / "nope.txt"), str(tmp_path))


def test_delete_to_trash(tmp_path):
    f = tmp_path / "del.txt"
    f.write_text("bye", encoding="utf-8")
    msg = file_ops.delete_item(str(f), permanent=False)
    assert "回收站" in msg


def test_delete_step_string_false_is_recycle_bin(monkeypatch):
    """步骤参数是字符串：\"false\" 不能被当成 True 走永久删除。"""
    from dandanzhushou.core import engine as engine_mod

    calls: dict[str, object] = {}
    monkeypatch.setattr(engine_mod.access, "require",
                        lambda role, perm: calls.__setitem__("perm", perm))
    monkeypatch.setattr(engine_mod.file_ops, "delete_item",
                        lambda src, permanent: calls.__setitem__("permanent", permanent))

    class _Engine:
        role = "standard"
        _as_bool = staticmethod(engine_mod.TaskEngine._as_bool)

    engine_mod.TaskEngine._exec_file(
        _Engine(), "file_delete", {"src": "x.txt", "permanent": "false"})
    assert calls["perm"] == "file.delete_trash"
    assert calls["permanent"] is False


@pytest.mark.skipif(os.name != "nt", reason="系统目录防护仅 Windows 路径规则")
def test_delete_protected_system_path_refused(tmp_path):
    import sys
    # 1) 系统目录（及其内部内容）一律拒绝，且在任何磁盘操作之前触发
    sysroot = os.environ.get("SystemRoot") or "C:\\Windows"
    with pytest.raises(PermissionError):
        file_ops.delete_item(sysroot + "\\System32")
    with pytest.raises(PermissionError):
        file_ops.delete_item(sysroot + "\\System32", permanent=True)
    # 2) 盘符根目录拒绝
    drive = sysroot[:3]            # 如 C:\
    with pytest.raises(PermissionError):
        file_ops.delete_item(drive)
    # 3) 普通用户文件不受影响（防误伤）
    f = tmp_path / "ok.txt"
    f.write_text("x", encoding="utf-8")
    assert "回收站" in file_ops.delete_item(str(f))


# ---------------------------------------------------------------------------
# 任务存储
# ---------------------------------------------------------------------------
def test_task_crud_roundtrip():
    task = Task(name="t1", steps=[Step("wait", {"seconds": "1"})])
    storage.save_task(task)
    loaded = storage.load_task(task.id)
    assert loaded.name == "t1"
    assert loaded.steps[0].type == "wait"
    assert any(t.id == task.id for t in storage.load_all_tasks())
    storage.delete_task(task.id)
    with pytest.raises(KeyError):
        storage.load_task(task.id)


def test_task_export_import(tmp_path):
    task = Task(name="导出测试", steps=[Step("app_start", {"target": "notepad"})])
    out = storage.export_task(task, str(tmp_path / "t.json"))
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["format_version"] == 1

    imported = storage.import_task(str(out))
    assert imported.name == "导出测试"
    assert imported.id != task.id  # 导入分配新 ID


# ---------------------------------------------------------------------------
# 权限
# ---------------------------------------------------------------------------
def test_rbac_matrix():
    assert access.has_permission("standard", "task.run")
    assert not access.has_permission("standard", "vault.export")
    assert access.has_permission("admin", "vault.export")
    assert not access.has_permission("any", "not.a.perm")


def test_rbac_require_raises_and_audit():
    with pytest.raises(access.PermissionError_):
        access.require("standard", "api.manage")
    access.require("admin", "api.manage")
