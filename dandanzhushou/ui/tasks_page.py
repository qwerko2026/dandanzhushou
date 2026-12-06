# -*- coding: utf-8 -*-
"""任务页：左侧任务库，右侧「积木面板 + 拖拽步骤编辑器 + 运行控制台」。"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QMimeData, Qt, QTimer, Signal
from PySide6.QtGui import QDrag
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu,
    QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox,
    QSplitter, QTextEdit, QVBoxLayout, QWidget, QDialog, QDialogButtonBox,
)

from dandanzhushou.core import CATEGORY_ORDER, STEP_SCHEMAS, Step, Task, storage
from dandanzhushou.security import access
from dandanzhushou.security.access import PermissionError_

_STEP_MIME = "application/x-dandan-step"


# ---------------------------------------------------------------------------
# 步骤参数编辑对话框（由 Schema 动态生成）
# ---------------------------------------------------------------------------
class StepEditDialog(QDialog):
    def __init__(self, step: Step, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.step = step
        schema = STEP_SCHEMAS[step.type]
        self.setWindowTitle(f"编辑步骤：{schema['label']}")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.widgets: dict[str, QWidget] = {}

        name_edit = QLineEdit(step.name)
        name_edit.setPlaceholderText("留空则使用自动名称")
        form.addRow("步骤备注", name_edit)
        self.widgets["__name__"] = name_edit

        for spec in schema["params"]:
            value = str(step.params.get(spec.key, ""))
            if spec.kind == "bool":
                w = QCheckBox()
                # 未设置时用 placeholder 作为初始态（如 contains 默认 true）；
                # 否则一打开对话框点 OK，就会把引擎默认值静默盖成 false
                init = value.lower() if value else spec.placeholder.strip().lower()
                w.setChecked(init in ("true", "1", "yes", "on"))
                form.addRow(spec.label, w)
            elif spec.kind == "int":
                w = QSpinBox()
                w.setRange(0, 100_000)
                # 未设置时用 placeholder 作为初值（如 timeout_s 默认 8）；
                # 否则 QSpinBox 从 0 起步，点 OK 会把「重试 8s」盖成「0s」
                if value.isdigit():
                    w.setValue(int(value))
                elif spec.placeholder.strip().isdigit():
                    w.setValue(int(spec.placeholder.strip()))
                else:
                    w.setValue(0)
                form.addRow(spec.label, w)
            elif spec.kind == "longtext":
                w = QTextEdit()
                w.setPlainText(value)
                w.setFixedHeight(70)
                form.addRow(spec.label, w)
            elif spec.kind == "path":
                box = QWidget()
                bl = QHBoxLayout(box)
                bl.setContentsMargins(0, 0, 0, 0)
                edit = QLineEdit(value)
                edit.setPlaceholderText(spec.placeholder)
                btn = QPushButton("浏览…")
                btn.clicked.connect(lambda _=False, e=edit, k=spec.key: self._pick(e, k))
                bl.addWidget(edit)
                bl.addWidget(btn)
                w = edit
                form.addRow(spec.label, box)
            else:
                w = QLineEdit(value)
                w.setPlaceholderText(spec.placeholder)
                form.addRow(spec.label, w)
            self.widgets[spec.key] = w
        layout.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                QDialogButtonBox.StandardButton.Cancel)
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        layout.addWidget(btns)

    def _pick(self, edit: QLineEdit, key: str) -> None:
        if key in ("dst",):
            p = QFileDialog.getExistingDirectory(self, "选择目标文件夹")
        elif key in ("path", "save_path"):
            p, _ = QFileDialog.getSaveFileName(self, "选择保存位置")
        else:
            p, _ = QFileDialog.getOpenFileName(self, "选择文件")
        if p:
            edit.setText(p)

    def apply_to(self, step: Step) -> None:
        step.name = self.widgets["__name__"].text().strip()
        for spec in STEP_SCHEMAS[step.type]["params"]:
            w = self.widgets[spec.key]
            if isinstance(w, QCheckBox):
                step.params[spec.key] = "true" if w.isChecked() else "false"
            elif isinstance(w, QSpinBox):
                step.params[spec.key] = str(w.value())
            elif isinstance(w, QTextEdit):
                step.params[spec.key] = w.toPlainText().strip()
            else:
                step.params[spec.key] = w.text().strip()


# ---------------------------------------------------------------------------
# 积木面板（拖拽源）
# ---------------------------------------------------------------------------
class StepPalette(QListWidget):
    """积木面板：拖出去是复制，本体保留；双击/回车亦可直接追加。"""

    step_activated = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 关键修复：QListWidget 默认 NoDragDrop，不开启 DragEnabled 时
        # 视图永远不会回调 startDrag()，积木表现为「只能点选、拖不动」。
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        # itemActivated：双击或按回车键触发（单击不触发，避免误加一堆）
        self.itemActivated.connect(
            lambda item: self.step_activated.emit(
                item.data(Qt.ItemDataRole.UserRole)))

    def startDrag(self, actions) -> None:  # noqa: N802
        item = self.currentItem()
        if item is None:
            return
        drag = QDrag(self)
        mime = QMimeData()
        step_type = item.data(Qt.ItemDataRole.UserRole)
        mime.setData(_STEP_MIME, step_type.encode("utf-8"))
        mime.setText(step_type)
        drag.setMimeData(mime)
        drag.exec(Qt.DropAction.CopyAction)


# ---------------------------------------------------------------------------
# 步骤列表（放置目标 + 内部排序）
# ---------------------------------------------------------------------------
class StepsList(QListWidget):
    steps_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.itemDoubleClicked.connect(self._edit_current)

    def add_step(self, step: Step, index: int | None = None) -> None:
        item = QListWidgetItem()
        item.setText(("☑ " if step.enabled else "☐ ") + step.display_name())
        item.setData(Qt.ItemDataRole.UserRole, step)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if step.enabled else Qt.CheckState.Unchecked)
        if index is None:
            self.addItem(item)
        else:
            self.insertItem(max(0, min(index, self.count())), item)
        self.setCurrentItem(item)

    def steps(self) -> list[Step]:
        result: list[Step] = []
        for i in range(self.count()):
            item = self.item(i)
            step: Step = item.data(Qt.ItemDataRole.UserRole)
            step.enabled = item.checkState() == Qt.CheckState.Checked
            result.append(step)
        return result

    def set_step_state(self, index: int, state: str) -> None:
        if 0 <= index < self.count():
            prefix = {"running": "🔄 ", "done": "✅ ", "error": "❌ ",
                      "skipped": "⏭ "}.get(state, "• ")
            item = self.item(index)
            step: Step = item.data(Qt.ItemDataRole.UserRole)
            item.setText(("☑ " if step.enabled else "☐ ") + prefix + step.display_name())

    # ---- 拖放 ----
    def dropEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasFormat(_STEP_MIME):
            step_type = bytes(event.mimeData().data(_STEP_MIME)).decode("utf-8")
            index = self.indexAt(event.position().toPoint() if hasattr(event, "position")
                                 else event.pos()).row()
            if index < 0:
                index = self.count()
            self.add_step(Step(step_type), index=index)
            self.steps_changed.emit()
            event.acceptProposedAction()
            return
        before = self.steps()
        super().dropEvent(event)
        after = self.steps()
        if [s.id for s in before] != [s.id for s in after]:
            self.steps_changed.emit()

    def _menu(self, pos) -> None:
        item = self.itemAt(pos)
        if item is None:
            return
        menu = QMenu(self)
        act_edit = menu.addAction("编辑参数…")
        act_dup = menu.addAction("复制此步骤")
        act_del = menu.addAction("删除")
        chosen = menu.exec(self.mapToGlobal(pos))
        step: Step = item.data(Qt.ItemDataRole.UserRole)
        if chosen == act_edit:
            self._edit_item(item)
        elif chosen == act_dup:
            import copy
            self.add_step(copy.deepcopy(step))
            self.steps_changed.emit()
        elif chosen == act_del:
            self.takeItem(self.row(item))
            self.steps_changed.emit()

    def _edit_current(self, item: QListWidgetItem) -> None:
        self._edit_item(item)

    def _edit_item(self, item: QListWidgetItem) -> None:
        step: Step = item.data(Qt.ItemDataRole.UserRole)
        dlg = StepEditDialog(step, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            dlg.apply_to(step)
            item.setText(("☑ " if step.enabled else "☐ ") + step.display_name())
            self.steps_changed.emit()


# ---------------------------------------------------------------------------
# 任务页
# ---------------------------------------------------------------------------
class TasksPage(QWidget):
    def __init__(self, settings, runner: Callable[[Task], None],
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.runner = runner
        self.task: Task | None = None
        self._stop_callback: Callable[[], None] | None = None
        self._loading = False
        self._running = False
        self._lib_buttons: list[QPushButton] = []
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._auto_save)
        self._build()
        self.reload_tasks()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(10)

        header = QHBoxLayout()
        title = QLabel("任务")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        root.addLayout(header)

        body = QHBoxLayout()
        body.setSpacing(10)

        # ---- 左：任务库 ----
        left = QFrame()
        left.setObjectName("Card")
        left.setFixedWidth(228)
        ll = QVBoxLayout(left)
        ll.setContentsMargins(10, 10, 10, 10)
        ll.setSpacing(8)
        lib_title = QLabel("任务库")
        lib_title.setStyleSheet("font-weight:600;")
        ll.addWidget(lib_title)
        self.task_list = QListWidget()
        self.task_list.currentItemChanged.connect(self._on_select_task)
        ll.addWidget(self.task_list, 1)
        for text, slot in (("➕ 新建", self._new_task),
                           ("📥 导入", self._import_task),
                           ("📤 导出", self._export_task),
                           ("🗑 删除", self._delete_task)):
            b = QPushButton(text)
            b.clicked.connect(slot)
            ll.addWidget(b)
            self._lib_buttons.append(b)
        body.addWidget(left)

        # ---- 右：编辑器 + 控制台 ----
        right = QVBoxLayout()
        right.setSpacing(10)
        form = QHBoxLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("任务名称")
        self.desc_edit = QLineEdit()
        self.desc_edit.setPlaceholderText("任务说明（可选）")
        form.addWidget(QLabel("名称"), 0)
        form.addWidget(self.name_edit, 2)
        form.addWidget(QLabel("说明"), 0)
        form.addWidget(self.desc_edit, 3)
        right.addLayout(form)

        splitter = QSplitter(Qt.Orientation.Vertical)

        editor_card = QFrame()
        editor_card.setObjectName("Card")
        el = QHBoxLayout(editor_card)
        el.setContentsMargins(10, 10, 10, 10)
        palette_box = QVBoxLayout()
        palette_box.setSpacing(8)
        pal_title = QLabel("步骤积木（拖到右侧，或双击/回车添加）")
        pal_title.setObjectName("Caption")
        palette_box.addWidget(pal_title)
        self.palette = StepPalette()
        for cat in CATEGORY_ORDER:
            for stype, schema in STEP_SCHEMAS.items():
                if schema["category"] != cat:
                    continue
                item = QListWidgetItem(f"[{cat}] {schema['label']}")
                item.setData(Qt.ItemDataRole.UserRole, stype)
                self.palette.addItem(item)
        self.palette.setToolTip("拖拽积木到右侧步骤列表；也可以双击直接添加")
        self.palette.step_activated.connect(self._append_step_from_palette)
        palette_box.addWidget(self.palette, 1)
        el.addLayout(palette_box, 2)

        steps_box = QVBoxLayout()
        steps_box.setSpacing(8)
        steps_title = QLabel("执行步骤（可拖动排序，双击编辑，右键复制/删除）")
        steps_title.setObjectName("Caption")
        steps_box.addWidget(steps_title)
        self.steps_list = StepsList()
        self.steps_list.steps_changed.connect(self._schedule_save)
        steps_box.addWidget(self.steps_list, 1)
        el.addLayout(steps_box, 3)
        splitter.addWidget(editor_card)

        console_card = QFrame()
        console_card.setObjectName("Card")
        cl = QVBoxLayout(console_card)
        cl.setContentsMargins(10, 10, 10, 10)
        cl.setSpacing(8)
        row = QHBoxLayout()
        self.btn_run = QPushButton("▶ 运行")
        self.btn_run.setObjectName("primary")
        self.btn_stop = QPushButton("■ 停止")
        self.btn_stop.setEnabled(False)
        self.btn_run.clicked.connect(self._run)
        self.btn_stop.clicked.connect(self._stop)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        row.addWidget(self.btn_run)
        row.addWidget(self.btn_stop)
        row.addWidget(self.progress, 1)
        cl.addLayout(row)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setPlaceholderText("任务执行日志将显示在这里…")
        cl.addWidget(self.log_view, 1)
        splitter.addWidget(console_card)
        splitter.setSizes([380, 220])
        right.addWidget(splitter, 1)
        body.addLayout(right, 1)
        root.addLayout(body, 1)

        self.name_edit.textChanged.connect(self._schedule_save)
        self.desc_edit.textChanged.connect(self._schedule_save)

    # ------------------------------------------------------------------
    def reload_tasks(self, select_id: str | None = None) -> None:
        self._loading = True
        self.task_list.blockSignals(True)
        self.task_list.clear()
        tasks = storage.load_all_tasks()
        for t in tasks:
            item = QListWidgetItem(t.name)
            item.setData(Qt.ItemDataRole.UserRole, t.id)
            self.task_list.addItem(item)
            if t.id == select_id:
                self.task_list.setCurrentItem(item)
        self.task_list.blockSignals(False)
        self._loading = False
        if self.task_list.currentItem() is None and tasks:
            self.task_list.setCurrentRow(0)
        elif self.task_list.currentItem() is None:
            self._new_task()

    def _load_into_editor(self, task: Task) -> None:
        self._loading = True
        self.task = task
        self.name_edit.setText(task.name)
        self.desc_edit.setText(task.description)
        self.steps_list.clear()
        for step in task.steps:
            self.steps_list.add_step(step)
        self._loading = False

    def _on_select_task(self, item: QListWidgetItem | None) -> None:
        if item is None or self._loading:
            return
        task_id = item.data(Qt.ItemDataRole.UserRole)
        try:
            self._load_into_editor(storage.load_task(task_id))
        except KeyError:
            pass

    def _append_step_from_palette(self, step_type: str) -> None:
        """双击/回车积木：追加到步骤列表末尾（拖拽的兜底交互）。"""
        self.steps_list.add_step(Step(step_type))
        self.steps_list.steps_changed.emit()

    # ------------------------------------------------------------------
    def _collect_editor(self) -> Task | None:
        if self.task is None:
            return None
        self.task.name = self.name_edit.text().strip() or "未命名任务"
        self.task.description = self.desc_edit.text().strip()
        self.task.steps = self.steps_list.steps()
        return self.task

    def _schedule_save(self, *_args) -> None:
        if not self._loading and self.task is not None:
            self._save_timer.start(600)

    def _auto_save(self) -> None:
        task = self._collect_editor()
        if task and task.steps is not None:
            try:
                storage.save_task(task)
            except OSError as exc:
                # 自动保存是后台定时器，弹窗会打扰编辑；只在日志区留痕
                self._log("error", f"自动保存失败：{exc}")
                return
            self._sync_library_item(task)

    def _sync_library_item(self, task: Task) -> None:
        """把自动保存的任务同步进左侧任务库。

        历史 bug：点「➕ 新建」后任务只写入磁盘，列表不新增条目，用户在
        任务库里看不到刚建的任务，要等导入/删除触发整表刷新才出现。
        已存在则只更新名称；新任务静默追加并选中（_loading 期间不回灌
        编辑器，避免输入名称时焦点被重置）。
        """
        for i in range(self.task_list.count()):
            item = self.task_list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == task.id:
                if item.text() != task.name:
                    item.setText(task.name)
                return
        item = QListWidgetItem(task.name)
        item.setData(Qt.ItemDataRole.UserRole, task.id)
        self._loading = True
        try:
            self.task_list.addItem(item)
            self.task_list.setCurrentItem(item)
        finally:
            self._loading = False

    def _new_task(self) -> None:
        self._load_into_editor(Task(name="新建任务"))
        self.task_list.clearSelection()
        # 新任务从干净的控制台开始：否则上一条任务的进度/日志会残留，
        # 用户点「运行」前会误以为新任务已在执行
        self.progress.setValue(0)
        self.log_view.clear()

    def _delete_task(self) -> None:
        item = self.task_list.currentItem()
        if item is None or self.task is None:
            return
        try:
            access.require(self.settings.role, "task.edit")
        except PermissionError_ as exc:
            QMessageBox.warning(self, "权限不足", str(exc))
            return
        if QMessageBox.question(self, "删除任务",
                                f"确定删除任务「{item.text()}」？") != QMessageBox.StandardButton.Yes:
            return
        storage.delete_task(self.task.id)
        self.reload_tasks()

    def _export_task(self) -> None:
        task = self._collect_editor()
        if task is None:
            return
        try:
            storage.save_task(task)
        except OSError as exc:
            QMessageBox.critical(self, "无法导出", f"任务保存失败：\n{exc}")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出任务", f"{task.name}.json", "任务文件 (*.json)")
        if path:
            storage.export_task(task, path)
            self._log("info", f"已导出：{path}")

    def _import_task(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入任务", "", "任务文件 (*.json)")
        if not path:
            return
        try:
            task = storage.import_task(path)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "导入失败", str(exc))
            return
        self.reload_tasks(select_id=task.id)

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def execute_external(self, task: Task) -> None:
        """供 AI 对话页调用：载入外部计划并立即执行。"""
        if self._running:
            # 必须在 save/重灌编辑器之前拦截：运行中换载任务会让引擎的
            # 步骤状态（按 index）标到另一个任务的列表上
            QMessageBox.warning(self, "正在运行任务",
                                "已有任务正在执行，新计划未载入。"
                                "请等待其完成或先停止当前任务。")
            return
        try:
            storage.save_task(task)
        except OSError:
            # 保存失败不阻断本次执行（例如安全软件锁住了数据目录）：
            # 由 _do_run 统一提示「未保存但会执行」，用户仍能完成任务
            pass
        else:
            self.reload_tasks(select_id=task.id)
        self._load_into_editor(task)
        self._do_run()

    def _run(self) -> None:
        self._do_run()

    def _do_run(self) -> None:
        if self._running:
            # 引擎正按序消费同一个 Task 对象：再次运行/换任务会让步骤状态
            # 与日志错位，甚至改写正在运行的任务内容
            QMessageBox.warning(self, "正在运行任务",
                                "已有任务正在执行，请等待其完成或先停止当前任务。")
            return
        task = self._collect_editor()
        if task is None:
            return
        if not task.steps:
            QMessageBox.information(self, "无法运行", "请先从左侧拖入至少一个步骤。")
            return
        save_error: OSError | None = None
        try:
            storage.save_task(task)
        except OSError as exc:
            # 数据目录被占用/无权限时仍允许本次执行，否则用户完全无法使用；
            # 只是任务不会出现在任务库，需在日志里说清楚
            save_error = exc
        else:
            self.reload_tasks(select_id=task.id)
        self.log_view.clear()
        self.progress.setValue(0)
        self.set_running_ui(True)
        if save_error is not None:
            self._log("warn",
                      f"⚠ 任务未能保存（{save_error}），本次仍会执行，"
                      "但不会出现在任务库中。")
        self.runner(task)

    def _stop(self) -> None:
        if self._stop_callback:
            self._stop_callback()

    def bind_stop(self, cb: Callable[[], None]) -> None:
        self._stop_callback = cb

    def set_running_ui(self, running: bool) -> None:
        self._running = running
        self.btn_run.setEnabled(not running)
        self.btn_stop.setEnabled(running)
        self._set_editing_enabled(not running)

    def _set_editing_enabled(self, enabled: bool) -> None:
        """运行中冻结任务编辑（引擎正按 index 消费同一个 Task 对象，
        此时改名/改步骤/切任务/删除会让步骤状态与日志错位）。"""
        self.name_edit.setReadOnly(not enabled)
        self.desc_edit.setReadOnly(not enabled)
        self.palette.setEnabled(enabled)
        self.steps_list.setEnabled(enabled)
        self.task_list.setEnabled(enabled)
        for b in self._lib_buttons:
            b.setEnabled(enabled)

    # ---- 引擎信号槽 ----
    def on_progress(self, current: int, total: int) -> None:
        pct = 100 if total == 0 else int(current / total * 100)
        self.progress.setValue(pct)

    def on_step_state(self, index: int, state: str) -> None:
        self.steps_list.set_step_state(index, state)

    def on_log(self, level: str, msg: str) -> None:
        self._log(level, msg)

    def on_finished(self, success: bool, summary: str) -> None:
        self.progress.setValue(100 if success else self.progress.value())
        self.set_running_ui(False)
        self._log("ok" if success else "error", summary)

    def _log(self, level: str, msg: str) -> None:
        icon = {"info": "ℹ", "ok": "✔", "warn": "⚠", "error": "✖"}.get(level, "•")
        self.log_view.appendPlainText(f"{icon} {msg}")
