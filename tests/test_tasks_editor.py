# -*- coding: utf-8 -*-
"""任务编辑器积木面板回归测试。

核心回归：StepPalette 曾继承 QListWidget 但从未 setDragEnabled(True)，
QListWidget 默认 NoDragDrop，视图永不回调 startDrag()，积木表现为
「只能点选、拖不动、点击没反应」。
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, QMimeData, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QDropEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QAbstractItemView  # noqa: E402

from dandanzhushou.config import Settings  # noqa: E402
from dandanzhushou.core import STEP_SCHEMAS, Step, storage  # noqa: E402
from dandanzhushou.ui.tasks_page import (  # noqa: E402
    StepEditDialog, StepPalette, StepsList, TasksPage, _STEP_MIME,
)

app = QApplication.instance() or QApplication([])


def test_dialog_ok_preserves_schema_defaults():
    """打开编辑对话框直接点 OK，不得把未填字段静默盖成 0/false。

    曾致：timeout_s 被盖成 "0"（重试 0s 立即放弃）、contains 被盖成
    "false"（包含匹配变完全匹配），视觉点击步骤因此必失败。
    """
    step = Step("screen_click_text")  # params 全空
    dlg = StepEditDialog(step)
    dlg.apply_to(step)
    assert step.params["timeout_s"] == "8"   # placeholder 即默认值
    assert step.params["contains"] == "true"
    # 已有值不被 placeholder 覆盖
    step2 = Step("screen_click_text", {"timeout_s": "15", "contains": "false"})
    dlg2 = StepEditDialog(step2)
    dlg2.apply_to(step2)
    assert step2.params["timeout_s"] == "15"
    assert step2.params["contains"] == "false"


def test_palette_drag_is_enabled():
    p = StepPalette()
    assert p.dragEnabled() is True
    assert p.dragDropMode() == QAbstractItemView.DragDropMode.DragOnly
    assert p.defaultDropAction() == Qt.DropAction.CopyAction


def test_palette_items_are_drag_enabled_and_hold_type():
    page = TasksPage(Settings(), lambda _t: None)
    assert page.palette.count() == len(STEP_SCHEMAS)
    item = page.palette.item(0)
    assert item.flags() & Qt.ItemFlag.ItemIsDragEnabled
    assert item.data(Qt.ItemDataRole.UserRole) in STEP_SCHEMAS


def test_steps_list_items_are_drag_enabled_for_reorder():
    lst = StepsList()
    lst.add_step(Step("web_open"))
    item = lst.item(0)
    assert item.flags() & Qt.ItemFlag.ItemIsDragEnabled
    assert lst.dragDropMode() == QAbstractItemView.DragDropMode.DragDrop


def test_synthetic_palette_drop_adds_step():
    """模拟从积木面板拖一个积木到步骤列表（与真实拖放走同一 dropEvent）。"""
    lst = StepsList()
    mime = QMimeData()
    mime.setData(_STEP_MIME, b"web_open")
    mime.setText("web_open")
    ev = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime,
                    Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                    QEvent.Type.Drop)
    lst.dropEvent(ev)
    assert ev.isAccepted()
    assert lst.count() == 1
    step = lst.item(0).data(Qt.ItemDataRole.UserRole)
    assert step.type == "web_open"


def test_double_click_palette_appends_step():
    """双击/回车积木必须把步骤加进列表（拖拽之外的兜底交互）。"""
    page = TasksPage(Settings(), lambda _t: None)
    n0 = page.steps_list.count()
    stype = page.palette.item(2).data(Qt.ItemDataRole.UserRole)
    page.palette.step_activated.emit(stype)
    app.processEvents()
    assert page.steps_list.count() == n0 + 1
    step = page.steps_list.item(n0).data(Qt.ItemDataRole.UserRole)
    assert step.type == stype


def test_new_task_autosave_immediately_visible_in_library():
    """回归：新建任务自动保存后必须立即出现在任务库。

    历史 bug：点「➕ 新建」后任务只写磁盘，左侧列表不插入条目，要等
    导入/删除触发整表刷新才看得到刚建的任务。
    """
    page = TasksPage(Settings(), lambda _t: None)
    page._new_task()
    page.name_edit.setText("回归-自动保存可见")
    page.steps_list.add_step(Step("wait", {"seconds": "1"}))
    page._auto_save()
    app.processEvents()
    assert page.task is not None
    ids = [page.task_list.item(i).data(Qt.ItemDataRole.UserRole)
           for i in range(page.task_list.count())]
    assert page.task.id in ids
    # 列表与磁盘严格一致（不缺项也不多项）
    assert page.task_list.count() == len(storage.load_all_tasks())


# ---------------------------------------------------------------------------
# 运行中互斥（本轮回归修复）
# ---------------------------------------------------------------------------
def test_running_state_blocks_reentry_and_editing(monkeypatch):
    """运行中：再次运行/外部执行被拒绝，编辑器全部冻结。

    引擎正按 index 消费同一个 Task 对象，此时改步骤/换任务会让步骤
    状态与日志错位，甚至改写正在运行的任务内容。
    """
    from dandanzhushou.core import Task

    warned: list = []
    monkeypatch.setattr("dandanzhushou.ui.tasks_page.QMessageBox.warning",
                        lambda *a, **k: warned.append(a[-1]))
    page = TasksPage(Settings(), lambda _t: None)

    page.set_running_ui(True)
    assert page._running is True
    assert page.btn_run.isEnabled() is False
    assert page.btn_stop.isEnabled() is True
    assert page.steps_list.isEnabled() is False
    assert page.palette.isEnabled() is False
    assert page.task_list.isEnabled() is False
    assert page.name_edit.isReadOnly() is True
    for b in page._lib_buttons:
        assert b.isEnabled() is False

    # 对话页入口（execute_external）必须在污染编辑器之前被拦截
    n_items = page.steps_list.count()
    page.execute_external(Task(name="对话页新任务", steps=[Step("wait")]))
    assert page.steps_list.count() == n_items

    # UI 入口（_do_run）同样被拒绝
    page._do_run()
    assert page.steps_list.count() == n_items
    assert len(warned) == 2
    assert all("已有任务正在执行" in str(w) for w in warned)

    page.set_running_ui(False)
    assert page._running is False
    assert page.steps_list.isEnabled() is True
    assert page.btn_run.isEnabled() is True
