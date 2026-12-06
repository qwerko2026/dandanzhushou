# -*- coding: utf-8 -*-
"""监控中心单元测试：环形历史、窗口统计、阈值告警、任务台账、每日报告。"""
import time

from dandanzhushou.core.monitor import (
    Alert,
    MetricsHistory,
    Monitor,
    Sample,
    TaskLedger,
)


def _sample(t: float, cpu: float, mem: float, rx: float = 0.0) -> Sample:
    s = Sample(t=t, cpu_pct=cpu, mem_pct=mem, net_rx_bps=rx)
    s._net_rx = 0.0        # noqa: SLF001 手造采样无需速率字段
    s._net_tx = 0.0        # noqa: SLF001
    s._disk_read = -1      # noqa: SLF001
    s._disk_write = -1     # noqa: SLF001
    return s


class TestMetricsHistory:
    def test_window_cutoff(self):
        h = MetricsHistory(maxlen=100)
        now = time.time()
        for i in range(10):
            h.push(_sample(now - i * 60, cpu=10 + i, mem=50))
        # 只统计最近 5 分钟（含边界）
        win = h.window(300)
        assert all(s.t >= now - 300 for s in win)
        assert len(win) <= 6

    def test_ring_evicts_oldest(self):
        h = MetricsHistory(maxlen=3)
        now = time.time()
        h.push(_sample(now, cpu=1, mem=50))
        h.push(_sample(now, cpu=2, mem=50))
        h.push(_sample(now, cpu=3, mem=50))
        h.push(_sample(now, cpu=4, mem=50))
        values = [s.cpu_pct for s in h.window(60)]
        assert values == [2, 3, 4]

    def test_series_buckets_down_sample(self):
        h = MetricsHistory(maxlen=1000)
        now = time.time()
        for i in range(100):
            h.push(_sample(now + i, cpu=i % 10, mem=50))
        series = h.series("cpu_pct", 200, max_points=10)
        assert 0 < len(series) <= 10
        # 降采样后仍保持时间升序
        assert all(series[i][0] <= series[i + 1][0]
                   for i in range(len(series) - 1))

    def test_series_empty_when_no_data(self):
        h = MetricsHistory()
        assert h.series("cpu_pct", 300) == []
        assert h.stats("cpu_pct", 300)["latest"] == 0.0

    def test_stats_aggregates(self):
        h = MetricsHistory()
        now = time.time()
        for i in range(10):
            h.push(_sample(now + i, cpu=10 * (i + 1), mem=50))
        st = h.stats("cpu_pct", 60)
        assert st["latest"] == 100.0
        assert st["avg"] == 55.0
        assert st["max"] == 100.0
        assert st["p95"] >= 90.0


class TestTaskLedger:
    def test_fail_rate_window(self):
        ledger = TaskLedger()
        assert ledger.window()["total"] == 0
        for _ in range(8):
            ledger.record(ok=True, elapsed_s=1.0)
        for _ in range(2):
            ledger.record(ok=False)
        w = ledger.window()
        assert w["total"] == 10
        assert w["failed"] == 2
        assert abs(w["fail_rate"] - 0.2) < 1e-9
        assert w["avg_elapsed_s"] == 1.0

    def test_window_ignores_old_items(self):
        ledger = TaskLedger()
        ledger.record(ok=False)
        now = time.time()
        # 直接塞一条过期记录（时间回拨 60 分钟）
        ledger._items.append((now - 3600, "failed", 0.0))  # noqa: SLF001
        w = ledger.window(900)
        assert w["total"] == 1          # 过期记录被窗口过滤

    def test_cancelled_counted_separately(self):
        ledger = TaskLedger()
        for _ in range(4):
            ledger.record(ok=True)
        ledger.record(ok=False)
        ledger.record(ok=False, outcome="cancelled")
        w = ledger.window()
        assert (w["done"], w["failed"], w["cancelled"]) == (4, 1, 1)
        # 失败率分母只算 done+failed：取消不稀释、也不放大失败率
        assert abs(w["fail_rate"] - 0.2) < 1e-9
        assert abs(w["cancel_rate"] - 1 / 6) < 1e-4

    def test_all_cancelled_has_zero_fail_rate(self):
        ledger = TaskLedger()
        for _ in range(5):
            ledger.record(ok=False, outcome="cancelled")
        w = ledger.window()
        assert w["failed"] == 0 and w["done"] == 0
        assert w["fail_rate"] == 0.0
        assert w["cancel_rate"] == 1.0


class MonitorTestBase:
    """构造未启动线程的监控器。"""

    def _monitor(self) -> Monitor:
        return Monitor(interval=5.0)


class TestAlerts(MonitorTestBase):
    def test_cpu_alert_once_then_recover(self):
        m = self._monitor()
        m._check_sample(_sample(time.time(), 99.0, 10.0))  # noqa: SLF001
        m._check_sample(_sample(time.time(), 99.0, 10.0))  # noqa: SLF001
        assert len(m.alerts) == 1
        assert m.alerts[0].metric == "cpu"
        assert "85" in m.alerts[0].message
        # 回落后复位，再次越阈会产生新告警
        m._check_recover(_sample(time.time(), 40.0, 10.0))  # noqa: SLF001
        m._check_sample(_sample(time.time(), 99.0, 10.0))  # noqa: SLF001
        assert len(m.alerts) == 2

    def test_mem_alert(self):
        m = self._monitor()
        m._check_sample(_sample(time.time(), 10.0, 95.0))  # noqa: SLF001
        assert m.alerts[0].metric == "mem"

    def test_fail_rate_alert_needs_enough_samples(self):
        m = self._monitor()
        m.record_task_outcome(ok=False)
        assert len(m.alerts) == 0        # 样本不足 10 不告警
        for _ in range(7):
            m.record_task_outcome(ok=True)
        m.record_task_outcome(ok=False)
        m.record_task_outcome(ok=False)  # 10 个里失败 3 个 = 30%
        assert any(a.metric == "fail_rate" for a in m.alerts)

    def test_cancelled_not_counted_in_fail_alert(self):
        m = self._monitor()
        # 大量取消：总样本远超 10，但真正跑完的只有 9 个 —— 不该告警
        for _ in range(20):
            m.record_task_outcome(ok=False, outcome="cancelled")
        for _ in range(9):
            m.record_task_outcome(ok=True)
        assert not any(a.metric == "fail_rate" for a in m.alerts)
        # 取消也不填充失败率分母：再加 1 个成功才够样本量，仍然失败率为 0
        m.record_task_outcome(ok=True)
        assert not any(a.metric == "fail_rate" for a in m.alerts)

    def test_on_alert_callback(self):
        m = self._monitor()
        seen: list[Alert] = []
        m.on_alert = seen.append
        m._check_sample(_sample(time.time(), 95.0, 10.0))  # noqa: SLF001
        assert len(seen) == 1 and seen[0].metric == "cpu"

    def test_alert_to_dict(self):
        a = Alert(time.time(), "cpu", 90.0, "消息")
        d = a.to_dict()
        assert d["metric"] == "cpu" and d["message"] == "消息"


class TestCollectAndStats(MonitorTestBase):
    def test_collect_real_system(self):
        m = self._monitor()
        s = m.collect()
        assert s.t > 0
        # 真实系统里 CPU/内存可能为任意值，但结构必须完整
        assert 0.0 <= s.cpu_pct <= 100.0 or s.cpu_pct == 0.0
        assert 0.0 <= s.mem_pct <= 100.0
        d = s.to_dict()
        assert "cpu_pct" in d and "mem_used_mb" in d

    def test_stats_structure(self):
        m = self._monitor()
        m.history.push(_sample(time.time(), 30.0, 40.0, rx=1024))
        st = m.stats(300)
        assert set(st["system"]) == {
            "cpu", "mem", "mem_mb", "net_rx", "net_tx",
            "disk_read", "disk_write"}
        assert st["system"]["cpu"]["latest"] == 30.0
        assert st["tasks"]["total"] == 0
        assert st["alerts"] == []

    def test_daily_report_writes_real_files(self, tmp_path):
        m = self._monitor()
        now = time.time()
        # 铺 2 小时稀疏历史，保证统计窗口有数据
        for i in range(24):
            m.history.push(_sample(now - i * 300, cpu=20 + i, mem=50))
        for _ in range(8):
            m.record_task_outcome(ok=True, elapsed_s=1.0)
        m.record_task_outcome(ok=False)
        m.record_task_outcome(ok=False, outcome="cancelled")
        path = m.daily_report(hours=2.0)
        assert path.exists()
        text = path.read_text(encoding="utf-8")
        assert "关键指标" in text
        assert "任务执行" in text
        assert "取消 1" in text        # 取消写入三态明细，且不参与失败率
        assert "异常检测" in text
        assert "优化建议" in text

    def test_report_suggests_on_high_memory(self, tmp_path):
        m = self._monitor()
        now = time.time()
        for i in range(12):
            m.history.push(_sample(now - i * 300, cpu=10, mem=95))
        path = m.daily_report(hours=1.0)
        text = path.read_text(encoding="utf-8")
        assert "内存" in text          # 高内存应触发对应建议

    def test_stop_sets_event(self):
        m = self._monitor()
        m.stop()
        assert m._stop.is_set()  # noqa: SLF001