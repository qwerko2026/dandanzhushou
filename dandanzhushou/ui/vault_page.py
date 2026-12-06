# -*- coding: utf-8 -*-
"""凭据库页：最小必要的个人信息管理（AES-256-GCM 加密落盘）。"""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton,
    QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from dandanzhushou.security import access
from dandanzhushou.security.access import PermissionError_
from dandanzhushou.security.vault import Vault


class EntryDialog(QDialog):
    def __init__(self, parent: QWidget | None = None,
                 site: str = "", username: str = "", secret: str = "",
                 purpose: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("凭据信息")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.site = QLineEdit(site)
        self.site.setPlaceholderText("例如：公司OA，用于任务中的 ${公司OA:username} 引用")
        self.username = QLineEdit(username)
        self.secret = QLineEdit(secret)
        self.secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.purpose = QTextEdit(purpose)
        self.purpose.setPlaceholderText("请填写用途，例如：仅用于公司OA系统自动登录")
        self.purpose.setFixedHeight(60)
        form.addRow("站点标识 *", self.site)
        form.addRow("用户名 *", self.username)
        form.addRow("口令 *", self.secret)
        form.addRow("用途说明 *", self.purpose)
        layout.addLayout(form)
        notice = QLabel("🔒 全部字段将以 AES-256-GCM 加密存储，仅用于你指定的自动填表场景。")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)


class VaultPage(QWidget):
    # 权限不足时请求切换到管理员（由主窗口切到设置页，一步提权）
    admin_requested = Signal()

    def __init__(self, settings, vault: Vault, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.vault = vault
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("凭据库（本地加密）")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        self.btn_add = QPushButton("➕ 新增凭据")
        self.btn_add.setObjectName("primary")
        self.btn_edit = QPushButton("编辑")
        self.btn_del = QPushButton("删除")
        self.btn_export = QPushButton("📤 导出加密备份")
        self.btn_clear = QPushButton("⚠ 一键清除全部")
        self.btn_clear.setObjectName("danger")
        for b in (self.btn_add, self.btn_edit, self.btn_del,
                  self.btn_export, self.btn_clear):
            header.addWidget(b)
        root.addLayout(header)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["站点", "用户名", "口令", "用途", "创建时间"])
        self.table.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.doubleClicked.connect(self._edit)
        root.addWidget(self.table, 1)

        self.btn_add.clicked.connect(self._add)
        self.btn_edit.clicked.connect(self._edit)
        self.btn_del.clicked.connect(self._delete)
        self.btn_export.clicked.connect(self._export)
        self.btn_clear.clicked.connect(self._clear)

    def refresh(self) -> None:
        try:
            entries = self.vault.list_entries()
        except PermissionError_ as exc:
            QMessageBox.warning(self, "权限不足", str(exc))
            entries = []
        self.table.setRowCount(len(entries))
        for row, e in enumerate(entries):
            values = [e.site, e.username, "••••••••", e.purpose,
                      time.strftime("%Y-%m-%d %H:%M", time.localtime(e.created_at))]
            for col, v in enumerate(values):
                self.table.setItem(row, col, QTableWidgetItem(v))

    def showEvent(self, event) -> None:  # noqa: N802
        self.refresh()
        super().showEvent(event)

    # ------------------------------------------------------------------
    def _selected_id(self) -> str | None:
        row = self.table.currentRow()
        if row < 0:
            QMessageBox.information(self, "提示", "请先选择一条凭据")
            return None
        entries = self.vault._load()
        if row >= len(entries):
            return None
        return entries[row].id

    def _add(self) -> None:
        dlg = EntryDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.vault.add(dlg.site.text(), dlg.username.text(),
                           dlg.secret.text(), dlg.purpose.toPlainText())
        except (ValueError, PermissionError_) as exc:
            QMessageBox.warning(self, "无法保存", str(exc))
            return
        self.refresh()

    def _edit(self, *_args) -> None:
        entry_id = self._selected_id()
        if entry_id is None:
            return
        entries = {e.id: e for e in self.vault._load()}
        e = entries.get(entry_id)
        if e is None:
            return
        dlg = EntryDialog(self, e.site, e.username, e.secret, e.purpose)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.vault.update(entry_id, site=dlg.site.text(),
                             username=dlg.username.text(),
                             secret=dlg.secret.text(),
                             purpose=dlg.purpose.toPlainText())
        except (ValueError, PermissionError_) as exc:
            QMessageBox.warning(self, "无法保存", str(exc))
            return
        self.refresh()

    def _delete(self) -> None:
        entry_id = self._selected_id()
        if entry_id is None:
            return
        # 最小权限：删除不可逆，standard 先被拦下并给一键提权入口
        try:
            access.require(self.vault.role, "vault.delete")
        except PermissionError_ as exc:
            reply = QMessageBox.question(
                self, "需要管理员权限",
                f"{exc}\n\n是否立即前往「设置」切换为管理员？")
            if reply == QMessageBox.StandardButton.Yes:
                self.admin_requested.emit()
            return

        entries = {e.id: e for e in self.vault._load()}
        e = entries.get(entry_id)
        site = e.site if e is not None else "该凭据"
        # 输入站点名二次确认：不可逆操作不能靠一次误点
        typed, ok = QInputDialog.getText(
            self, "删除凭据（不可恢复）",
            f"将永久删除「{site}」的凭据，删除后无法恢复。\n"
            f"请输入站点名「{site}」以确认：")
        if not ok:
            return
        if not site or typed.strip() != site.strip():
            QMessageBox.information(self, "已取消",
                                    "输入的站点名不一致，凭据未删除。")
            return
        try:
            self.vault.delete(entry_id)
        except KeyError:
            QMessageBox.information(self, "凭据不存在",
                                    "该凭据可能已被删除，列表即将刷新。")
            self.refresh()
            return
        except PermissionError_ as exc:
            QMessageBox.warning(self, "权限不足", str(exc))
            return
        self.refresh()

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出加密凭据备份", "dandanzhushou_vault.dat",
            "加密备份 (*.dat)")
        if not path:
            return
        try:
            count = self.vault.export_encrypted(path)
        except PermissionError_ as exc:
            QMessageBox.warning(self, "需要管理员权限", str(exc))
            return
        QMessageBox.information(
            self, "导出成功",
            f"已导出 {count} 条凭据的加密文件（非明文）：\n{path}\n"
            "请妥善保管，并通过安全渠道传输。")

    def _clear(self) -> None:
        reply = QMessageBox.critical(
            self, "一键清除", "将永久删除全部凭据，且无法恢复。确定继续吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            self.vault.clear()
        except PermissionError_ as exc:
            QMessageBox.warning(self, "需要管理员权限", str(exc))
            return
        self.refresh()
