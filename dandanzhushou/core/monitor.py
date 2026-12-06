# -*- coding: utf-8 -*-
"""系统监控中心：资源采样、环形历史、阈值告警、每日性能报告。

纯线程实现（不依赖 Qt），同时服务于监控仪表盘与每日性能报告：

- 采样线程每隔 ``interval`` 秒采集 CPU/内存/网络/磁盘指标（默认 5 秒，
  满足「检测间隔 ≤5 秒」要求），保留最近 25 小时环形历史；
- 阈值告警：CPU>85%、内存>90%、任务失败率>5%，仅在「从正常跨越到
  超阈」时触发一次，避免一夜刷屏；越阈明细写入每日报告；
- 任务侧统计：调用 ``record_task_outcome``（GUI 引擎与 API 调度器
  共用）得到完成/失败/取消三态计数与平均耗时；失败率只统计真失败，
  用户主动取消单独计数——取消不是故障，不得推高失败率告警（否则告警
  长期噪声化，等于监控失效）；
- 每日性能报告：写入 ``DATA_DIR/reports/``，含关键指标、异常检测
  结果与优化建议；数字全部来自实测采样，不产生虚构指标。
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from dandanzhushou.config import DATA_DIR

try:
    import psutil
except ImportError:  # pragma: no cover - 依赖缺失时降级为空采样
    psutil = None

REPORTS_DIR = DATA_DIR / "reports"

# 告警阈值（与需求对齐）；内存阈值按 8GB 物理内存口径
CPU_ALERT_PCT = 85.0
MEM_ALERT_PCT = 90.0
FAIL_RATE_ALERT = 0.05

# 任务终态：取消是用户意图，不是故障，必须与失败分开计数
OUTCOMES = ("done", "failed", "cancelled")


@dataclass
class Sample:
    """一次资源采样快照（速率类指标为两次采样间的平均速率）。"""

    t: float = 0.0
    cpu_pct: float = 0.0            # 全核 CPU 使用率（0-100）
    mem_pct: float = 0.0            # 内存使用率（0-100）
    mem_used_mb: float = 0.0        # 实际物理内存占用
    net_rx_bps: float = 0.0         # 网络下行速率（字节/秒）
    net_tx_bps: float = 0.0         # 网络上行速率（字节/秒）
    disk_read_bps: float = 0.0      # 磁盘读取速率（字节/秒）
    disk_write_bps: float = 0.0     # 磁盘写入速率（字节/秒）

    def to_dict(self) -> dict:
        return {"t": round(self.t, 1), "cpu_pct": round(self.cpu_pct, 1),
                "mem_pct": round(self.mem_pct, 1),
                "mem_used_mb": round(self.mem_used_mb, 1),
                "net_rx_bps": round(self.net_rx_bps, 0),
                "net_tx_bps": round(self.net_tx_bps, 0),
                "disk_read_bps": round(self.disk_read_bps, 0),
                "disk_write_bps": round(self.disk_write_bps, 0)}


class MetricsHistory:
    """定长环形历史，支持按窗口/时间分桶读取（5 分钟/1 小时/24 小时）。"""

    def __init__(self, maxlen: int = 18_000) -> None:
        # 默认 18_000 个 @5s ≈ 25 小时，覆盖 24 小时窗口
        self._buf: deque[Sample] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def push(self, sample: Sample) -> None:
        with self._lock:
            self._buf.append(sample)

    def window(self, seconds: float) -> list[Sample]:
        """返回最近 ``seconds`` 内的采样（升序）。"""
        cutoff = time.time() - seconds
        with self._lock:
            return [s for s in self._buf if s.t >= cutoff]

    def series(self, key: str, seconds: float,
               max_points: int = 120) -> list[tuple[float, float]]:
        """按时间分桶降采样，返回 (时间, 指标) 序列，供图表绘制。"""
        samples = self.window(seconds)
        if not samples:
            return []
        if len(samples) <= max_points:
            return [(s.t, getattr(s, key)) for s in samples]
        bucket_n = len(samples) // max_points + 1
        out: list[tuple[float, float]] = []
        for i in range(max_points):
            chunk = samples[i * bucket_n:(i + 1) * bucket_n]
            if not chunk:
                break
            out.append((chunk[-1].t,
                        sum(getattr(s, key) for s in chunk) / len(chunk)))
        return out

    def stats(self, key: str, seconds: float) -> dict:
        """窗口统计：最新值 / 均值 / 峰值 / P95。"""
        samples = self.window(seconds)
        if not samples:
            return {"latest": 0.0, "avg": 0.0, "max": 0.0, "p95": 0.0}
        values = sorted(getattr(s, key) for s in samples)
        idx = min(len(values) - 1, int(len(values) * 0.95))
        return {
            "latest": getattr(samples[-1], key),
            "avg": sum(values) / len(values),
            "max": values[-1],
            "p95": values[idx],
        }


class TaskLedger:
    """任务结果台账：最近 N 次任务的三态结果与耗时（15 分钟滑动窗口）。"""

    def __init__(self, maxlen: int = 1000) -> None:
        self._items: deque[tuple[float, str, float]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def record(self, ok: bool = True, elapsed_s: float = 0.0,
               outcome: str | None = None) -> None:
        """记录一次任务结果。

        ``ok`` 保留为位置参数（既有调用方/测试的兼容口径）；
        ``outcome`` 显式传 ``done/failed/cancelled`` 时优先采用——取消
        绝不能落成失败，否则失败率与告警都会失真。
        """
        state = outcome if outcome in OUTCOMES else ("done" if ok else "failed")
        with self._lock:
            self._items.append((time.time(), state, float(elapsed_s)))

    def window(self, seconds: float = 900.0) -> dict:
        cutoff = time.time() - seconds
        with self._lock:
            items = [it for it in self._items if it[0] >= cutoff]
        total = len(items)
        failed = sum(1 for _, state, _ in items if state == "failed")
        cancelled = sum(1 for _, state, _ in items if state == "cancelled")
        done = total - failed - cancelled
        executed = done + failed          # 真正跑完的样本，取消不参与失败率
        elapsed = [e for _, _, e in items if e > 0]
        return {
            "total": total,
            "done": done,
            "failed": failed,
            "cancelled": cancelled,
            "fail_rate": round(failed / executed, 4) if executed else 0.0,
            "cancel_rate": round(cancelled / total, 4) if total else 0.0,
            "avg_elapsed_s": round(sum(elapsed) / len(elapsed), 2)
            if elapsed else 0.0,
        }


@dataclass
class Alert:
    t: float
    metric: str                    # cpu / mem / fail_rate
    value: float
    message: str

    def to_dict(self) -> dict:
        return {"t": round(self.t, 1), "metric": self.metric,
                "value": round(self.value, 1),
                "message": self.message}


class Monitor(threading.Thread):
    """后台采样线程 + 阈值告警 + 每日性能报告。"""

    def __init__(self, interval: float = 5.0, history_hours: float = 25.0,
                 task_window_s: float = 900.0) -> None:
        super().__init__(name="ddc-monitor", daemon=True)
        self.interval = max(0.5, float(interval))
        self.history = MetricsHistory(
            maxlen=max(120, int(history_hours * 3600 / self.interval)))
        self.ledger = TaskLedger()
        self.task_window_s = task_window_s
        self.alerts: deque[Alert] = deque(maxlen=200)
        self._alerting: dict[str, bool] = {}
        self._stop = threading.Event()
        self._scheduler = None          # 可选：任务调度中心引用
        self._last_sample: Sample | None = None
        self._sample_fail_streak = 0    # 连续采样失败计数（观测采样线程健康）
        self.on_alert = None            # 可选回调 on_alert(Alert)

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def set_scheduler(self, scheduler) -> None:
        """注入调度中心，仪表盘即可叠加队列统计。"""
        self._scheduler = scheduler

    def record_task_outcome(self, ok: bool = True, elapsed_s: float = 0.0,
                            outcome: str | None = None) -> None:
        """记录任务结果；``outcome`` 传 cancelled 时不计入失败率。"""
        self.ledger.record(ok, elapsed_s, outcome)
        self._check_fail_rate()

    def collect(self) -> Sample:
        """采集一次资源快照（速率指标为与上次采样间的平均值）。"""
        if psutil is None:  # pragma: no cover
            return Sample(t=time.time())
        now = time.time()
        cpu = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        s = Sample(t=now, cpu_pct=cpu, mem_pct=mem.percent,
                   mem_used_mb=mem.used / 1_048_576)
        try:
            net = psutil.net_io_counters()
            disk = psutil.disk_io_counters()
        except (AttributeError, OSError):  # 少数环境无磁盘计数
            return s
        prev = self._last_sample
        if prev is not None:
            dt = max(0.1, now - prev.t)
            s.net_rx_bps = max(0, net.bytes_recv - prev._net_rx) / dt   # noqa: SLF001
            s.net_tx_bps = max(0, net.bytes_sent - prev._net_tx) / dt   # noqa: SLF001
            if disk is not None and prev._disk_read >= 0:               # noqa: SLF001
                s.disk_read_bps = max(0, disk.read_bytes - prev._disk_read) / dt  # noqa: SLF001
                s.disk_write_bps = max(0, disk.write_bytes - prev._disk_write) / dt  # noqa: SLF001
        s._net_rx = net.bytes_recv                                     # noqa: SLF001
        s._net_tx = net.bytes_sent                                     # noqa: SLF001
        s._disk_read = disk.read_bytes if disk else -1                 # noqa: SLF001
        s._disk_write = disk.write_bytes if disk else -1               # noqa: SLF001
        self._last_sample = s
        return s

    def stats(self, window_s: float = 300.0) -> dict:
        """仪表盘聚合视图：系统指标 + 任务指标 + （可选）调度队列。"""
        out: dict = {
            "system": {
                "cpu": self.history.stats("cpu_pct", window_s),
                "mem": self.history.stats("mem_pct", window_s),
                "mem_mb": self.history.stats("mem_used_mb", window_s),
                "net_rx": self.history.stats("net_rx_bps", window_s),
                "net_tx": self.history.stats("net_tx_bps", window_s),
                "disk_read": self.history.stats("disk_read_bps", window_s),
                "disk_write": self.history.stats("disk_write_bps", window_s),
            },
            "tasks": self.ledger.window(self.task_window_s),
            "alerts": [a.to_dict() for a in list(self.alerts)[-20:]],
        }
        if self._scheduler is not None:
            out["scheduler"] = self._scheduler.stats()
        return out

    # ------------------------------------------------------------------
    # 告警与报告
    # ------------------------------------------------------------------
    def _check_fail_rate(self) -> None:
        w = self.ledger.window(self.task_window_s)
        executed = w["done"] + w["failed"]     # 取消不计入告警样本
        if executed >= 10 and w["fail_rate"] > FAIL_RATE_ALERT:
            self._emit_alert("fail_rate", round(w["fail_rate"] * 100, 1),
                             f"近 15 分钟任务失败率 {w['fail_rate']:.1%}，"
                             f"超过阈值 5%（{w['failed']}/{executed}）")

    def _check_sample(self, s: Sample) -> None:
        if s.cpu_pct > CPU_ALERT_PCT:
            self._emit_alert("cpu", round(s.cpu_pct, 1),
                             f"CPU 使用率 {s.cpu_pct:.0f}% 超过阈值 85%")
        if s.mem_pct > MEM_ALERT_PCT:
            self._emit_alert("mem", round(s.mem_pct, 1),
                             f"内存使用率 {s.mem_pct:.0f}% 超过阈值 90%")

    def _emit_alert(self, metric: str, value: float, message: str) -> None:
        """只在「正常 → 超阈」跨越时告警一次，回落复位。"""
        was = self._alerting.get(metric, False)
        if was:
            return
        self._alerting[metric] = True
        alert = Alert(time.time(), metric, value, message)
        self.alerts.append(alert)
        if self.on_alert is not None:
            try:
                self.on_alert(alert)
            except Exception:  # noqa: BLE001 - 回调异常不影响监控
                pass

    def _check_recover(self, s: Sample) -> None:
        if s.cpu_pct <= CPU_ALERT_PCT:
            self._alerting["cpu"] = False
        if s.mem_pct <= MEM_ALERT_PCT:
            self._alerting["mem"] = False
        if self.ledger.window(self.task_window_s)["fail_rate"] <= \
                FAIL_RATE_ALERT:
            self._alerting["fail_rate"] = False

    def daily_report(self, hours: float = 24.0) -> Path:
        """生成每日性能报告（Markdown + JSON），返回 MD 文件路径。

        全部数字来自历史采样窗口，不达标即如实列出差距与建议。
        """
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        day = time.strftime("%Y-%m-%d")
        cpu = self.history.stats("cpu_pct", hours * 3600)
        mem = self.history.stats("mem_pct", hours * 3600)
        mem_mb = self.history.stats("mem_used_mb", hours * 3600)
        net_rx = self.history.stats("net_rx_bps", hours * 3600)
        net_tx = self.history.stats("net_tx_bps", hours * 3600)
        disk_r = self.history.stats("disk_read_bps", hours * 3600)
        disk_w = self.history.stats("disk_write_bps", hours * 3600)
        tasks = self.ledger.window(hours * 3600)
        window_alerts = [a for a in self.alerts
                         if a.t >= time.time() - hours * 3600]
        over_cpu = [a for a in window_alerts if a.metric == "cpu"]
        over_mem = [a for a in window_alerts if a.metric == "mem"]
        over_fail = [a for a in window_alerts if a.metric == "fail_rate"]

        # 建议全部为规则模板，基于实测数字触发，不虚构效果
        suggestions: list[str] = []
        if mem["p95"] > 80:
            suggestions.append(
                "内存 P95 使用率达 %.0f%%：接近 8GB 环境上限，建议减小调度器"
                "并行度（max_workers），或关闭「本地 AI 大脑」以释放约 2.5GB；"
                "必要时将部分任务转到接口批量执行。" % mem["p95"])
        if cpu["p95"] > 70:
            suggestions.append(
                "CPU P95 使用率 %.0f%%：模型推理期间属正常；如无大脑任务仍"
                "居高，检查并发任务数并适当调低调度器 max_workers。" % cpu["p95"])
        if tasks["fail_rate"] > FAIL_RATE_ALERT:
            suggestions.append(
                "任务失败率 %.1f%% 超阈：优先检查失败任务日志中的步骤参数，"
                "确认目标路径/软件名是否有效；大批量失败时暂停自动重试。" %
                (tasks["fail_rate"] * 100))
        if not suggestions:
            suggestions.append(
                "各项指标均在阈值内：保持现有配置，可按需在「设置」中调低"
                "监控采样间隔以节省资源。")

        data = {
            "date": day, "generated_at": stamp,
            "cpu_pct": cpu, "mem_pct": mem, "mem_used_mb": mem_mb,
            "net_rx_bps": net_rx, "net_tx_bps": net_tx,
            "disk_read_bps": disk_r, "disk_write_bps": disk_w,
            "tasks": tasks,
            "alerts": [a.to_dict() for a in window_alerts],
        }
        (REPORTS_DIR / f"perf_{stamp}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        lines = [
            f"# 蛋蛋助手 性能分析报告（{day}）",
            "",
            "> 生成时间：%s ｜ 数据窗口：最近 %.0f 小时实测采样" % (stamp, hours),
            "",
            "## 关键指标", "",
            "| 指标 | 最新 | 均值 | 峰值 | P95 |",
            "|---|---|---|---|---|",
            f"| CPU 使用率 | {cpu['latest']:.0f}% | {cpu['avg']:.0f}% | {cpu['max']:.0f}% | {cpu['p95']:.0f}% |",
            f"| 内存使用率 | {mem['latest']:.0f}% | {mem['avg']:.0f}% | {mem['max']:.0f}% | {mem['p95']:.0f}% |",
            f"| 内存占用 | {mem_mb['latest']:.0f}MB | {mem_mb['avg']:.0f}MB | {mem_mb['max']:.0f}MB | {mem_mb['p95']:.0f}MB |",
            f"| 网络下行 | {net_rx['latest']/1024:.0f}KB/s | {net_rx['avg']/1024:.0f}KB/s | {net_rx['max']/1024:.0f}KB/s | {net_rx['p95']/1024:.0f}KB/s |",
            f"| 网络上行 | {net_tx['latest']/1024:.0f}KB/s | {net_tx['avg']/1024:.0f}KB/s | {net_tx['max']/1024:.0f}KB/s | {net_tx['p95']/1024:.0f}KB/s |",
            f"| 磁盘读 | {disk_r['latest']/1024:.0f}KB/s | {disk_r['avg']/1024:.0f}KB/s | {disk_r['max']/1024:.0f}KB/s | {disk_r['p95']/1024:.0f}KB/s |",
            f"| 磁盘写 | {disk_w['latest']/1024:.0f}KB/s | {disk_w['avg']/1024:.0f}KB/s | {disk_w['max']/1024:.0f}KB/s | {disk_w['p95']/1024:.0f}KB/s |",
            "",
            "## 任务执行",
            "",
            f"- 窗口内执行任务：{tasks['total']} 个（成功 {tasks['done']} / "
            f"失败 {tasks['failed']} / 取消 {tasks['cancelled']}）",
            f"- 失败率：{tasks['fail_rate']:.1%}（阈值 5%，取消不计入）｜ "
            f"取消率：{tasks['cancel_rate']:.1%} ｜ "
            f"平均耗时：{tasks['avg_elapsed_s']}s",
            "",
            "## 异常检测",
            "",
            f"- 告警总数：{len(window_alerts)}（CPU {len(over_cpu)} / 内存 "
            f"{len(over_mem)} / 失败率 {len(over_fail)}）",
        ]
        if window_alerts:
            lines.append("")
            for a in window_alerts[-20:]:
                lines.append(f"- {time.strftime('%H:%M:%S', time.localtime(a.t))} "
                             f"[{a.metric}] {a.message}")
        lines += ["", "## 优化建议", ""]
        lines += [f"- {s}" for s in suggestions]
        lines += ["", "---", "",
                  "*本报告由监控中心在退出时/手动触发自动生成，指标均为本机"
                  "实测采样。*"]
        out_path = REPORTS_DIR / f"perf_{stamp}.md"
        out_path.write_text("\n".join(lines), encoding="utf-8")
        return out_path

    # ------------------------------------------------------------------
    # 采样线程
    # ------------------------------------------------------------------
    def run(self) -> None:  # noqa: D401 - 线程入口
        while not self._stop.is_set():
            try:
                sample = self.collect()
                self.history.push(sample)
                self._check_sample(sample)
                self._check_recover(sample)
            except Exception:  # noqa: BLE001 - 采样异常自愈，不断线程
                # 线程要存活，但绝不能静默：连续失败要留痕（进告警列表，
                # 仪表盘与日报可见），否则历史冻结、告警失效且无任何线索
                self._sample_fail_streak += 1
                if self._sample_fail_streak % 12 == 0:  # 5s 间隔约每分钟一次
                    self.alerts.append(Alert(
                        time.time(), "sample_error", 0,
                        f"资源采样已连续失败 {self._sample_fail_streak} 次，"
                        "期间监控数据缺失，请检查系统权限"))
            else:
                self._sample_fail_streak = 0
            self._stop.wait(self.interval)

    def stop(self) -> None:
        self._stop.set()