# -*- coding: utf-8 -*-
"""实时监控仪表盘：指标卡片、自绘折线图、告警列表与手动采样/报告。

本页是纯展示层：全部数据来自后台采样线程 ``Monitor``（threading.Thread）。
页面用 QTimer 每 1 秒做一次轻量重绘（读取聚合统计与历史序列），不自行发起
采样——采样节奏由后台线程负责。因此即使 ``psutil`` 缺失、或历史还为空，
页面也能稳定显示全零/占位内容而不崩溃。

图表用 QPainter 自绘（网格 + 坐标轴刻度 + 折线 + 图例），刻意不引入
matplotlib，避免为一张仪表盘拖入重量级依赖。
"""
from __future__ import annotations

import time

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QButtonGroup, QFrame, QGridLayout, QHBoxLayout, QLabel, QListWidget,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

from dandanzhushou.ui import theme

# 图表时间窗：标签 -> monitor.history.series 的 seconds 参数
_WINDOWS: list[tuple[str, int]] = [
    ("5 分钟", 300),
    ("1 小时", 3600),
    ("24 小时", 86400),
]

# 卡片状态阈值（与 core/monitor.py 保持一致，仅用于阈值着色）
_CPU_ALERT = 85.0
_MEM_ALERT = 90.0
_FAIL_RATE_ALERT = 0.05

# 时间窗切换按钮样式（选中态高亮）
_WIN_BTN_QSS = (
    "QPushButton { padding: 2px 10px; border-radius: 5px; }"
    "QPushButton:checked { background: #4d82ff; color: white; }"
)


class LineChart(QWidget):
    """自绘折线图：网格、坐标轴刻度、若干条折线与图例。"""

    def __init__(self, settings, unit: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._unit = unit
        # 待绘制序列：[(标签, 颜色角色, [(时间戳, 值), ...]), ...]
        self._data: list[tuple[str, str, list[tuple[float, float]]]] = []
        # X 轴固定时间域（t_start, t_end）：由时间窗给出，锚定「现在往回 N 秒」。
        # 关键：数据只有几分钟时，切到 1 小时/24 小时窗也能看到完整坐标轴跨度
        # （曲线贴在右侧），否则时间轴取数据自身范围会让「切窗口像没反应」。
        self._t_start: float | None = None
        self._t_end: float | None = None
        self.setMinimumHeight(170)

    def set_data(self, data: list[tuple[str, str, list[tuple[float, float]]]],
                 t_start: float | None = None,
                 t_end: float | None = None) -> None:
        """更新待绘制序列与固定时间域；标签/颜色角色由图表卡片给出。"""
        self._data = data
        self._t_start = t_start
        self._t_end = t_end
        self.update()

    def _colors(self) -> dict[str, str]:
        # 每次绘制现取主题色，不缓存：主题切换后下一帧即自动换色
        return theme.colors(self._settings.theme)

    def paintEvent(self, event) -> None:  # noqa: N802
        c = self._colors()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor(c["surface"]))

        empty = not self._data or all(not pts for _, _, pts in self._data)

        # 绘图区：左侧留 46px 给 Y 轴刻度，底部留 22px 给时间刻度
        left, top, right, bottom = 46, 6, 10, 22
        plot = self.rect().adjusted(left, top, -right, -bottom)
        if plot.width() <= 10 or plot.height() <= 10:
            painter.end()
            return

        # 时间域：优先用时间窗给定的固定域（[now-seconds, now]），
        # 退化为数据自身范围；两者都没有才画纯占位
        all_pts = [p for _, _, pts in self._data for p in pts]
        if self._t_start is not None and self._t_end is not None \
                and self._t_end > self._t_start:
            tmin, tmax = self._t_start, self._t_end
        elif all_pts:
            tmin, tmax = min(p[0] for p in all_pts), max(p[0] for p in all_pts)
        else:
            painter.setPen(QColor(c["subtext"]))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             "暂无采样数据")
            painter.end()
            return

        # 值域跟随数据；空数据时按单位给占位域（百分比 0-100）
        if all_pts:
            vmin = min(p[1] for p in all_pts)
            vmax = max(p[1] for p in all_pts)
            if vmax - vmin < 1e-6:
                vmax = vmin + 1.0
        else:
            vmin, vmax = (0.0, 100.0) if self._unit == "%" else (0.0, 1.0)

        grid = QColor(c["border"])
        text_color = QColor(c["subtext"])
        small = QFont()
        small.setPointSizeF(8.0)
        painter.setFont(small)

        # 水平网格 + Y 轴刻度（4 等分，自上而下从 hi 到 lo）
        for i in range(5):
            y = plot.top() + round(plot.height() * i / 4)
            painter.setPen(QPen(grid, 1))
            painter.drawLine(plot.left(), y, plot.right(), y)
            val = vmax - (vmax - vmin) * i / 4
            painter.setPen(text_color)
            painter.drawText(
                QRect(0, y - 8, left - 4, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                self._fmt(val))

        # X 轴时间刻度（4 个等分点）：窗口越长时间格式越粗
        span = tmax - tmin
        time_fmt = "%H:%M:%S" if span <= 1800 else \
            ("%m-%d %H:%M" if span >= 86400 else "%H:%M")
        for i in range(4):
            t = tmin + (tmax - tmin) * i / 3
            x = plot.left() + round(plot.width() * i / 3)
            painter.setPen(text_color)
            ts = time.strftime(time_fmt, time.localtime(t))
            tw = painter.fontMetrics().horizontalAdvance(ts)
            tx = plot.left() if i == 0 else \
                (plot.right() - tw if i == 3 else x - tw // 2)
            painter.drawText(QRect(tx, plot.bottom() + 3, tw + 8, 16),
                             Qt.AlignmentFlag.AlignLeft, ts)

        # 逐条绘制折线，并在左上角叠加图例（色块 + 标签）
        legend_x = plot.left() + 4
        legend_y = plot.top() + 4
        for label, role, pts in self._data:
            if not pts:
                continue
            color = QColor(c.get(role, c["primary"]))
            path = QPainterPath()
            for idx, (t, v) in enumerate(pts):
                x = plot.left() + (t - tmin) / (tmax - tmin) * plot.width()
                y = plot.top() + (vmax - v) / (vmax - vmin) * plot.height()
                if idx == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            painter.setPen(QPen(color, 2))
            painter.drawPath(path)
            painter.fillRect(QRect(legend_x, legend_y, 12, 4), color)
            painter.setPen(text_color)
            painter.drawText(
                QRect(legend_x + 16, legend_y - 8, 120, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                label)
            legend_x += 16 + painter.fontMetrics().horizontalAdvance(label) + 20
        if empty:
            # 有固定时间域但尚无数据：保留空网格与时间轴，仅在绘图区中央提示
            painter.setPen(QColor(c["subtext"]))
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, "暂无采样数据")
        painter.end()

    def _fmt(self, v: float) -> str:
        """Y 轴刻度格式化：百分比保留整数，较大速率缩为 M 单位。"""
        if self._unit == "%":
            return f"{v:.0f}%"
        if self._unit == "KB/s" and abs(v) >= 1024:
            return f"{v / 1024:.1f}M"
        return f"{v:.0f}" if self._unit else f"{v:.1f}"


class _ChartCard(QFrame):
    """标题 + 时间窗切换按钮 + 折线图的组合卡片。"""

    def __init__(self, settings, monitor, title: str,
                 specs: list[tuple[str, str, str, float]], unit: str,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self._monitor = monitor
        # specs：[(历史 key, 图例标签, 颜色角色, 缩放系数)]
        self._specs = specs
        self._seconds = _WINDOWS[0][1]
        self._build(settings, title, unit)

    def _build(self, settings, title: str, unit: str) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        # 标题 + 互斥时间窗按钮（QButtonGroup）
        head = QHBoxLayout()
        lbl = QLabel(title)
        lbl.setStyleSheet("font-weight:600;")
        head.addWidget(lbl)
        head.addStretch(1)
        self._btn_group = QButtonGroup(self)
        self._btn_group.setExclusive(True)
        for idx, (text, secs) in enumerate(_WINDOWS):
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setFixedHeight(22)
            btn.setStyleSheet(_WIN_BTN_QSS)
            btn.clicked.connect(lambda _=False, s=secs: self._on_window(s))
            self._btn_group.addButton(btn, idx)
            head.addWidget(btn)
            if idx == 0:
                btn.setChecked(True)
        lay.addLayout(head)

        self.chart = LineChart(settings, unit=unit)
        lay.addWidget(self.chart, 1)

    def _on_window(self, seconds: int) -> None:
        """切换时间窗后立即按新窗口重取序列。"""
        self._seconds = seconds
        self.refresh()

    def refresh(self) -> None:
        """按当前时间窗读取历史序列（做缩放），再交给图表重绘。

        X 轴固定为 [now-seconds, now]：软件运行时间短于窗口时，曲线只占
        右侧相应比例，用户切换时间窗能立刻看到坐标轴跨度变化。
        """
        data: list[tuple[str, str, list[tuple[float, float]]]] = []
        now = time.time()
        for key, label, role, scale in self._specs:
            pts = self._monitor.history.series(key, self._seconds)
            if scale != 1.0 and pts:
                pts = [(t, v * scale) for t, v in pts]
            data.append((label, role, pts))
        self.chart.set_data(data, now - self._seconds, now)


class MonitorPage(QWidget):
    """监控仪表盘页：指标卡片 + 双折线图 + 告警列表 + 手动操作。"""

    def __init__(self, settings, monitor, parent: QWidget | None = None,
                 scheduler_stats_fn=None) -> None:
        super().__init__(parent)
        self.settings = settings
        self.monitor = monitor
        self._sched_stats_fn = scheduler_stats_fn
        # 卡片控件：key -> (标题 QLabel, 数值 QLabel, 副行 QLabel 或 None)
        self._cards: dict[str, tuple[QLabel, QLabel, QLabel | None]] = {}
        self._last_alerts: list[str] = []
        self._build()

        # 每 1 秒刷新卡片与图表（只重绘读取，不采样；采样由 Monitor 线程负责）
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh)
        self._refresh()

    # ------------------------------------------------------------------
    def _build(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 16)
        root.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel("运行监控")
        title.setObjectName("PageTitle")
        header.addWidget(title)
        header.addStretch(1)
        root.addLayout(header)

        # ---- 顶部指标卡片（2 行 × 3 列）----
        grid = QGridLayout()
        grid.setSpacing(12)
        defs = [
            ("CPU 使用率", "cpu", False),
            ("内存使用率", "mem", True),
            ("网络下行", "net_rx", False),
            ("网络上行", "net_tx", False),
            ("任务统计（15 分钟）", "task", True),
            ("当前告警", "alert", False),
        ]
        for i, (title, key, with_sub) in enumerate(defs):
            self._metric_card(grid, i // 3, i % 3, title, key, with_sub)
        root.addLayout(grid)

        # ---- 中部双折线图 ----
        charts = QHBoxLayout()
        charts.setSpacing(10)
        self.chart_cpu_mem = _ChartCard(
            self.settings, self.monitor, "CPU / 内存使用率（%）",
            [("cpu_pct", "CPU", "primary", 1.0),
             ("mem_pct", "内存", "error", 1.0)], "%")
        self.chart_net = _ChartCard(
            self.settings, self.monitor, "网络速率（KB/s）",
            [("net_rx_bps", "下行", "primary", 1 / 1024),
             ("net_tx_bps", "上行", "warn", 1 / 1024)], "KB/s")
        charts.addWidget(self.chart_cpu_mem, 1)
        charts.addWidget(self.chart_net, 1)
        root.addLayout(charts, 3)

        # ---- 底部：告警列表 + 手动操作按钮 ----
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        alert_card = QFrame()
        alert_card.setObjectName("Card")
        al = QVBoxLayout(alert_card)
        al.setContentsMargins(12, 10, 12, 10)
        al.setSpacing(4)
        al.addWidget(QLabel("📢 告警（最近 20 条）"))
        self.alert_list = QListWidget()
        self.alert_list.setStyleSheet("background: transparent; border: none;")
        al.addWidget(self.alert_list, 1)
        bottom.addWidget(alert_card, 1)

        btn_col = QVBoxLayout()
        btn_col.setSpacing(8)
        self.btn_sample = QPushButton("⚡ 立即采样")
        self.btn_report = QPushButton("📄 生成今日报告")
        self.btn_sample.clicked.connect(self._manual_sample)
        self.btn_report.clicked.connect(self._gen_report)
        btn_col.addWidget(self.btn_sample)
        btn_col.addWidget(self.btn_report)
        btn_col.addStretch(1)
        bottom.addLayout(btn_col)
        root.addLayout(bottom, 2)

        # ---- 调度中心 Agent 观测（可选，有调度器接入时显示） ----
        self._agent_card = QFrame()
        self._agent_card.setObjectName("Card")
        ac = QVBoxLayout(self._agent_card)
        ac.setContentsMargins(12, 10, 12, 10)
        ac.setSpacing(4)
        ac.addWidget(QLabel("🤖 调度中心 · 按 Agent"))
        self._agent_list = QListWidget()
        self._agent_list.setStyleSheet("background: transparent; border: none;")
        ac.addWidget(self._agent_list, 1)
        bottom.insertWidget(0, self._agent_card, 1)
        self._agent_card.setVisible(self._sched_stats_fn is not None)

    def _metric_card(self, grid: QGridLayout, row: int, col: int,
                     title: str, key: str, with_sub: bool) -> None:
        """创建一张指标卡片并登记其标题/数值/副行标签，供刷新回填。"""
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(2)
        t = QLabel(title)
        t.setObjectName("Caption")
        v = QLabel("--")
        v.setObjectName("StatNumber")
        lay.addWidget(t)
        lay.addWidget(v)
        sub: QLabel | None = None
        if with_sub:
            sub = QLabel("")
            sub.setObjectName("Caption")
            lay.addWidget(sub)
        grid.addWidget(card, row, col)
        self._cards[key] = (t, v, sub)

    # ------------------------------------------------------------------
    def _colors(self) -> dict[str, str]:
        return theme.colors(self.settings.theme)

    def _refresh(self) -> None:
        """定时槽：聚合统计 -> 卡片着色 -> 图表序列 -> 告警列表。"""
        stats = self.monitor.stats(300)
        self._update_cards(stats)
        self.chart_cpu_mem.refresh()
        self.chart_net.refresh()
        self._update_alerts(stats["alerts"])
        if self._sched_stats_fn is not None:
            self._update_agents()

    def _update_cards(self, stats: dict) -> None:
        """按当前主题现取颜色刷新卡片数值与状态色。"""
        c = self._colors()
        s = stats["system"]
        tasks = stats["tasks"]

        # 超阈标红、接近阈值标黄、正常标绿（仅用于展示，判定阈值与后台一致）
        cpu_color = c["error"] if s["cpu"]["latest"] > _CPU_ALERT else \
            (c["warn"] if s["cpu"]["latest"] > _CPU_ALERT * 0.8 else c["ok"])
        mem_color = c["error"] if s["mem"]["latest"] > _MEM_ALERT else \
            (c["warn"] if s["mem"]["latest"] > _MEM_ALERT * 0.8 else c["ok"])
        fail_rate = tasks["fail_rate"]
        task_color = c["error"] if fail_rate > _FAIL_RATE_ALERT else c["ok"]
        done = tasks["done"]
        cancelled = tasks["cancelled"]
        sub = f"失败率 {fail_rate:.1%} · 平均 {tasks['avg_elapsed_s']}s"
        if cancelled:
            sub += f" · 取消 {cancelled}（{tasks['cancel_rate']:.0%}）"

        rows = {
            "cpu": (f"{s['cpu']['latest']:.0f}%", cpu_color, None),
            "mem": (f"{s['mem']['latest']:.0f}%", mem_color,
                    f"占用 {s['mem_mb']['latest']:.0f} MB"),
            "net_rx": (f"{s['net_rx']['latest'] / 1024:.1f} KB/s", c["ok"], None),
            "net_tx": (f"{s['net_tx']['latest'] / 1024:.1f} KB/s", c["ok"], None),
            "task": (f"完成 {done} / 失败 {tasks['failed']}",
                     task_color, sub),
            "alert": (f"{len(stats['alerts'])} 条",
                      c["warn"] if stats["alerts"] else c["ok"], None),
        }
        for key, (text, color, sub_text) in rows.items():
            _t, v, sub = self._cards[key]
            v.setText(text)
            # 字号/字重走 StatNumber 令牌，这里只按阈值实时换状态色
            v.setStyleSheet(f"color:{color};")
            if sub is not None and sub_text is not None:
                sub.setText(sub_text)

    def _update_alerts(self, alerts: list[dict]) -> None:
        """仅当内容变化时重建告警列表（避免每秒滚动抖动），最新在前。"""
        if not alerts:
            lines = ["暂无告警，系统运行正常。"]
        else:
            lines = [
                f"{time.strftime('%H:%M:%S', time.localtime(a['t']))}  "
                f"[{a['metric']}] {a['message']}" for a in reversed(alerts)
            ]
        if lines == self._last_alerts:
            return
        self._last_alerts = lines
        self.alert_list.clear()
        for line in lines:
            self.alert_list.addItem(line)

    def _update_agents(self) -> None:
        """刷新调度中心 Agent 面板（有调度器接入时）。"""
        try:
            stats = self._sched_stats_fn()
        except Exception:  # noqa: BLE001 - 调度器故障不影响监控页
            return
        agents = stats.get("agents", [])
        if not agents:
            lines = ["暂无活跃执行身份。"]
        else:
            lines = [
                f"{a['id']}  权重 {a['weight']}  "
                f"配额 {a['quota']}  在飞 {a['inflight']}  "
                f"排队 {a['pending']}  完成 {a['done']}  失败 {a['failed']}"
                for a in agents
            ]
        current = [self._agent_list.item(i).text()
                   for i in range(self._agent_list.count())]
        if lines != current:
            self._agent_list.clear()
            for line in lines:
                self._agent_list.addItem(line)

    # ------------------------------------------------------------------
    def _manual_sample(self) -> None:
        """手动触发一次采样：与后台线程一致地写入历史并做阈值判定。"""
        try:
            sample = self.monitor.collect()
            self.monitor.history.push(sample)
            self.monitor._check_sample(sample)    # noqa: SLF001
            self.monitor._check_recover(sample)   # noqa: SLF001
        except Exception:  # noqa: BLE001 - 采样失败不影响界面
            pass
        self._refresh()

    def _gen_report(self) -> None:
        """生成今日（最近 24h）性能报告，并弹窗告知文件路径。"""
        try:
            path = self.monitor.daily_report(24.0)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "报告生成失败", str(exc))
            return
        QMessageBox.information(self, "性能报告已生成", f"报告文件：\n{path}")

    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        # 可见时恢复刷新；隐藏时停表，避免后台空转
        self._timer.start()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._timer.stop()