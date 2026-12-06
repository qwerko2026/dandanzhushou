# -*- coding: utf-8 -*-
"""凭据库页 UI 回归：删除二次确认、权限拦截与一键提权入口。"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.security.vault import Vault  # noqa: E402
from dandanzhushou.ui import vault_page  # noqa: E402
from dandanzhushou.ui.vault_page import VaultPage  # noqa: E402

app = QApplication.instance() or QApplication([])


def _stub_boxes(monkeypatch, *, question=QMessageBox.StandardButton.No):
    """打桩所有弹窗：question 返回指定结果，其余记录调用但不阻塞。"""
    class _Box:
        StandardButton = QMessageBox.StandardButton
        messages: list[tuple[str, str]] = []

        @classmethod
        def question(cls, *a, **k):
            cls.messages.append(("question", a[2] if len(a) > 2 else ""))
            return question

        @classmethod
        def information(cls, *a, **k):
            cls.messages.append(("information", a[2] if len(a) > 2 else ""))

        @classmethod
        def warning(cls, *a, **k):
            cls.messages.append(("warning", a[2] if len(a) > 2 else ""))

        @classmethod
        def critical(cls, *a, **k):
            cls.messages.append(("critical", a[2] if len(a) > 2 else ""))
            return question

    monkeypatch.setattr(vault_page, "QMessageBox", _Box)
    return _Box


def _stub_input(monkeypatch, *, text: str = "", ok: bool = True):
    class _Input:
        @staticmethod
        def getText(*a, **k):
            return text, ok

    monkeypatch.setattr(vault_page, "QInputDialog", _Input)


def _page_with_entry(role: str = "admin") -> tuple[VaultPage, Vault, str]:
    admin = Vault("admin")
    admin.clear()
    e = admin.add("公司OA", "zhangsan", "p@ss", "仅用于OA自动登录")
    vault = admin if role == "admin" else Vault(role)
    page = VaultPage(Settings(role=role), vault)
    page.refresh()
    page.table.selectRow(0)
    return page, vault, e.id


def test_delete_aborted_by_confirmation(monkeypatch):
    page, vault, entry_id = _page_with_entry()
    _stub_boxes(monkeypatch)
    _stub_input(monkeypatch, text="公司OA", ok=False)
    page._delete()
    assert [x.id for x in vault.list_entries()] == [entry_id]
    vault.clear()


def test_delete_wrong_site_name_not_deleted(monkeypatch):
    page, vault, entry_id = _page_with_entry()
    box = _stub_boxes(monkeypatch)
    _stub_input(monkeypatch, text="公司OB", ok=True)
    page._delete()
    assert [x.id for x in vault.list_entries()] == [entry_id]
    assert any("不一致" in msg for _, msg in box.messages)
    vault.clear()


def test_delete_confirmed_removes_entry(monkeypatch):
    page, vault, entry_id = _page_with_entry()
    _stub_boxes(monkeypatch)
    _stub_input(monkeypatch, text="公司OA", ok=True)
    page._delete()
    assert vault.list_entries() == []
    vault.clear()


def test_standard_role_blocked_and_requests_admin(monkeypatch):
    page, vault, entry_id = _page_with_entry(role="standard")
    box = _stub_boxes(monkeypatch, question=QMessageBox.StandardButton.Yes)
    _stub_input(monkeypatch, text="公司OA", ok=True)
    fired: list[bool] = []
    page.admin_requested.connect(lambda: fired.append(True))
    page._delete()
    # 被权限拦下：不进入二次确认、不删除，只请求切到设置页提权
    assert [x.id for x in vault.list_entries()] == [entry_id]
    assert fired == [True]
    assert any(kind == "question" and "管理员" in msg
               for kind, msg in box.messages)
    Vault("admin").clear()
