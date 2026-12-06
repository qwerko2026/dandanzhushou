# -*- coding: utf-8 -*-
"""人工介入等待对话框（验证码/人机验证/登录交接等）。

行为契约（与 dandanzhushou/core/engine.py 的 _wait_user_action 配套）：
- 任务执行中遇到需要用户手动操作的环节时弹出，任务在工作线程暂停等待；
- **非模态**独立窗口（不挂主窗口父子关系，可被 Alt+Tab/任务栏切换到）：
  用户必须能同时操作它指向的浏览器/程序窗口（例如在网页窗口里登录），
  绝不能用模态对话框把待操作窗口挡住（2026-09-27 真机 bug：QDialog.exec()
  默认应用级模态，网页窗口被整体禁用，点任务栏只把焦点弹回本框）；
- 顶部显示操作指引，底部「我已操作完成，继续执行」手动确认；
- 倒计时归零进入超时态，给出「继续等待 / 重试操作 / 取消任务」三个选项；
- 工作线程可通过 close_from_worker("auto_done")（屏幕自动检测到完成）或
  "task_stopped"（任务被中止）主动关闭；
- 关闭时由主窗口把 {"status": "done"|"cancel", "timed_out": bool,
  "waited_s": float, "auto": bool} 回传队列；被用户点 × 关闭按 cancel 处理。
"""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
    QWidget,
)

_ACCENT = QColor("#2f7bf6")


class UserInteractionDialog(QDialog):
    def __init__(self, payload: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._payload = payload
        self._timeout_s = max(1.0, float(payload.get("timeout_s", 120)))
        self._check_text = str(payload.get("check_text", "")).strip()
        self._task_name = str(payload.get("task_name", "当前任务")).strip()
        self._started = time.monotonic()
        # 结果状态
        self._status = "cancel"
        self._timed_out = False
        self._auto = False
        self._finished = False
        self._timeout_shown = False
        self._timeout_tip: QLabel | None = None
        self._timeout_row: QHBoxLayout | None = None
        self._timeout_btns: list[QPushButton] = []

        # 关键：显式非模态。否则 exec() 会强制应用级模态；即便用 show()，
        # 挂父窗口的对话框也会打断用户在浏览器窗口里的登录等连续操作。
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setWindowTitle("需要你手动操作")
        self.setMinimumWidth(520)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        # 允许主窗口/网页窗口最小化或切走，本框独立留在任务栏可随时切回
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)

        root = QVBoxLayout(self)

        head = QLabel(
            f"任务「{self._task_name}」已暂停，等待你完成以下操作后继续执行。")
        head.setStyleSheet("color:#667;font-size:12px;")
        head.setWordWrap(True)
        root.addWidget(head)

        self._prompt = QLabel(str(payload.get("prompt", "")).strip() or "请完成页面上的操作")
        self._prompt.setWordWrap(True)
        self._prompt.setStyleSheet(
            "font-size:15px;font-weight:600;color:#222;background:#f0f5ff;"
            "border-radius:6px;padding:12px;")
        self._prompt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self._prompt)

        hint_text = (f"检测到屏幕出现「{self._check_text}」将自动继续；"
                     "也可完成后点击下方按钮手动确认。")
        if self._check_text:
            hint = QLabel(hint_text)
            hint.setWordWrap(True)
            hint.setStyleSheet("color:#667;font-size:12px;")
            root.addWidget(hint)

        self._countdown = QLabel()
        self._countdown.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._countdown.setStyleSheet("font-size:13px;color:#444;padding:6px 0;")
        root.addWidget(self._countdown)

        self._btn_done = QPushButton("我已操作完成，继续执行")
        self._btn_done.setDefault(True)
        self._btn_done.setMinimumHeight(38)
        self._btn_done.setStyleSheet(
            f"QPushButton{{background:{_ACCENT.name()};color:white;border:none;"
            "border-radius:6px;font-size:14px;font-weight:600;padding:8px 18px;}}"
            "QPushButton:hover{background:#2563eb;}")
        self._btn_done.clicked.connect(self._confirm_done)

        self._btn_cancel = QPushButton("取消任务")
        self._btn_cancel.clicked.connect(self._confirm_cancel)

        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self._btn_cancel)
        row.addWidget(self._btn_done)
        root.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)
        self._remaining = int(self._timeout_s)
        self._timer.start()

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def close_from_worker(self, reason: str) -> None:
        """工作线程主动关闭（auto_done 自动检测完成 / task_stopped 任务中止 /
        timeout 工作线程兜底放弃——弹窗链路疑似故障，对话框一并收尸）。"""
        if self._finished:
            return
        if reason == "auto_done":
            self._auto = True
            self._status = "done"
            self._finished = True
            self.accept()
        elif reason in ("task_stopped", "timeout"):
            self._status = "cancel"
            self._finished = True
            self.reject()
        # 其他 reason 忽略

    def result_dict(self) -> dict:
        return {
            "status": self._status,
            "timed_out": self._timed_out,
            "waited_s": round(time.monotonic() - self._started, 1),
            "auto": self._auto,
        }

    # ------------------------------------------------------------------
    # 交互
    # ------------------------------------------------------------------
    def _confirm_done(self) -> None:
        self._status = "done"
        self._finished = True
        self.accept()

    def _confirm_cancel(self) -> None:
        self._status = "cancel"
        self._finished = True
        self.reject()

    def reject(self) -> None:
        self._status = "cancel"
        self._finished = True
        super().reject()

    # ------------------------------------------------------------------
    # 倒计时 / 超时选项
    # ------------------------------------------------------------------
    def _tick(self) -> None:
        if self._timeout_shown or self._finished:
            return
        self._remaining -= 1
        if self._remaining > 0:
            self._countdown.setText(f"等待你完成操作… 剩余 {self._remaining} 秒")
            return
        self._enter_timeout()

    def _enter_timeout(self) -> None:
        self._timeout_shown = True
        self._timed_out = True
        self._timer.stop()
        self._countdown.setText("等待超时")
        self._countdown.setStyleSheet(
            "font-size:14px;font-weight:700;color:#d33;padding:6px 0;")
        self._countdown.setAlignment(Qt.AlignmentFlag.AlignCenter)

        tip = QLabel("超过预设等待时间你仍未完成操作。请选择：")
        tip.setStyleSheet("color:#444;font-size:13px;")
        tip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.layout().insertWidget(self.layout().indexOf(self._countdown) + 1, tip)

        btn_wait = QPushButton("继续等待")
        btn_wait.setToolTip("保持暂停，继续等待你完成操作")
        btn_wait.clicked.connect(lambda: self._reset_wait(False))
        btn_retry = QPushButton("重试操作")
        btn_retry.setToolTip("重新开始一段完整等待，并再次提示你操作")
        btn_retry.clicked.connect(lambda: self._reset_wait(True))

        row_item = self.layout().itemAt(self.layout().count() - 1)
        assert row_item is not None and row_item.layout() is not None
        row = row_item.layout()
        assert isinstance(row, QHBoxLayout)
        row.insertWidget(1, btn_retry)
        row.insertWidget(1, btn_wait)
        self._timeout_tip = tip
        self._timeout_row: QHBoxLayout = row
        self._timeout_btns = [btn_wait, btn_retry]
        self._btn_done.hide()
        QApplication.beep()
        QApplication.beep()

    def _reset_wait(self, retry: bool) -> None:
        """超时后用户选择「继续等待」或「重试操作」：恢复等待态重新倒计时。"""
        self._timeout_shown = False
        self._remaining = int(self._timeout_s)
        self._countdown.setText(f"等待你完成操作… 剩余 {self._remaining} 秒")
        self._countdown.setStyleSheet("font-size:13px;color:#444;padding:6px 0;")
        self._btn_done.show()
        layout = self.layout()
        for widget in self._timeout_btns:
            if widget is not None and widget.parent() is not None:
                self._timeout_row.removeWidget(widget)
                widget.deleteLater()
        self._timeout_btns = []
        if self._timeout_tip is not None:
            layout.removeWidget(self._timeout_tip)
            self._timeout_tip.deleteLater()
            self._timeout_tip = None
        QApplication.beep()
        self._timer.start()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._countdown.setText(f"等待你完成操作… 剩余 {self._remaining} 秒")
        QApplication.beep()
