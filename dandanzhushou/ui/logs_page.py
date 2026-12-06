# -*- coding: utf-8 -*-
"""安全审计日志页（只展示事件分类，不含请求原文等敏感内容）。"""
from __future__ import annotations

import json

from PySide6.QtWidgets import (
    QFileDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QPushButton,
    QVBoxLayout, QWidget,
)

from dandanzhushou.config import AUDIT_FILE
from dandanzhushou.security import access, audit
from dandanzhushou.security.access import PermissionError_


class LogsPage(QWidget):
    def __init__(self, settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)
        header = QHBoxLayout()
        title = QLabel("安全审计日志")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        btn_refresh = QPushButton("🔄 刷新")
        btn_export = QPushButton("📤 导出日志")
        btn_clear = QPushButton("清空日志")
        btn_refresh.clicked.connect(self.refresh)
        btn_export.clicked.connect(self._export)
        btn_clear.clicked.connect(self._clear)
        header.addWidget(btn_refresh)
        header.addWidget(btn_export)
        header.addWidget(btn_clear)
        root.addLayout(header)

        hint = QLabel("日志仅记录事件类型、合规分类与时间，用于安全审计；不包含请求内容、口令或路径参数。")
        hint.setObjectName("Caption")
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        root.addWidget(self.view, 1)
        self.refresh()

    def refresh(self) -> None:
        records = audit.read_tail(500)
        lines = [json.dumps(r, ensure_ascii=False) for r in records]
        self.view.setPlainText("\n".join(lines) or "（暂无记录）")

    def showEvent(self, event) -> None:  # noqa: N802
        self.refresh()
        super().showEvent(event)

    def _export(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "导出审计日志", "audit.log",
                                              "日志文件 (*.log)")
        if not path:
            return
        if not AUDIT_FILE.exists():
            QMessageBox.information(self, "暂无日志", "当前没有可导出的审计日志。")
            return
        import shutil
        try:
            shutil.copyfile(AUDIT_FILE, path)
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", str(exc))

    def _clear(self) -> None:
        try:
            access.require(self.settings.role, "data.clear")
        except PermissionError_ as exc:
            QMessageBox.warning(self, "需要管理员权限", str(exc))
            return
        if QMessageBox.question(
                self, "清空日志", "确定清空全部审计日志吗？此操作无法恢复。"
                ) != QMessageBox.StandardButton.Yes:
            return
        audit.clear_all()
        self.refresh()
