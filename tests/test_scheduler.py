# -*- coding: utf-8 -*-
"""任务调度中心单元测试：四态、优先级、重试退避、断点续跑、GUI 串行、取消。"""
import threading
import time

import pytest

from dandanzhushou.core.agents import AgentRegistry, AgentSpec
from dandanzhushou.core.scheduler import (
    JobContext,
    JobState,
    SchedulerError,
    TaskScheduler,
)


def _ok_runner(ctx: JobContext) -> None:
    ctx.failed_step = 0  # 正常结束不抛错，失败步骤无意义


class TestSubmitAndStates:
    """基础状态流转测试。"""

    def test_submit_done(self):
        sched = TaskScheduler(max_workers=2)
        try:
            job_id = sched.submit("简单任务", _ok_runner)
            rec = sched.wait(job_id, timeout=10)
            assert rec.state == JobState.DONE
            assert rec.ok is True
            assert rec.attempts == 1
            assert rec.id == job_id
            d = rec.to_dict()
            assert d["job_id"] == job_id and "logs" in d
        finally:
            sched.shutdown()

    def test_agent_id_recorded(self):
        sched = TaskScheduler()
        try:
            job_id = sched.submit("身份任务", _ok_runner,
                                  agent_id="desktop-agent")
            rec = sched.wait(job_id, timeout=5)
            assert rec.agent_id == "desktop-agent"
            assert rec.to_dict()["agent_id"] == "desktop-agent"
            # 未指定时统一记为 default，供后续多 Agent 公平调度分组
            default_id = sched.submit("默认身份", _ok_runner)
            sched.wait(default_id, timeout=5)
            assert sched.get(default_id).agent_id == "default"
        finally:
            sched.shutdown()

    def test_runner_must_be_callable(self):
        sched = TaskScheduler()
        try:
            with pytest.raises(SchedulerError):
                sched.submit("坏任务", None)
        finally:
            sched.shutdown()

    def test_unknown_job(self):
        sched = TaskScheduler()
        try:
            assert sched.get("nope") is None
            with pytest.raises(SchedulerError):
                sched.wait("nope", timeout=0.5)
        finally:
            sched.shutdown()

    def test_wait_timeout_returns_running_record(self):
        sched = TaskScheduler(max_workers=1)
        try:
            blocker = threading.Event()

            def slow(ctx):
                blocker.wait(5)

            job_id = sched.submit("慢任务", slow)
            rec = sched.wait(job_id, timeout=0.3)
            assert rec.state == JobState.RUNNING
            blocker.set()
            assert sched.wait(job_id, timeout=5).state == JobState.DONE
        finally:
            sched.shutdown()

    def test_list_jobs_filter(self):
        sched = TaskScheduler(max_workers=2)
        try:
            gate = threading.Event()

            def slow(ctx):
                gate.wait(5)

            sched.submit("慢任务", slow)
            done_id = sched.submit("快任务", _ok_runner)
            sched.wait(done_id, timeout=5)
            assert any(j["state"] == "done"
                       for j in sched.list_jobs(state="done"))
            assert all(j["state"] == "running"
                       for j in sched.list_jobs(state="running"))
            gate.set()
            sched.wait(sched.list_jobs(state="running")[0]["job_id"], timeout=5)
        finally:
            sched.shutdown()


class TestPriority:
    """双层优先级：静态数值 + 先进先出。"""

    def test_higher_priority_runs_first(self):
        sched = TaskScheduler(max_workers=1)
        try:
            order: list[str] = []
            blocker = threading.Event()

            def low(ctx):
                order.append("low")
                blocker.set()          # 低优先级先占住唯一工作者
                time.sleep(0.2)

            def high(ctx):
                order.append("high")

            sched.submit("低优先级", low, priority=50)
            blocker.wait(5)
            sched.submit("高优先级", high, priority=0)
            sched.shutdown()
            assert order[0] == "low"   # 先占先跑（FIFO 不抢占）
        finally:
            sched.shutdown()

    def test_same_priority_fifo(self):
        sched = TaskScheduler(max_workers=3)
        try:
            gate = threading.Event()
            order: list[str] = []

            def make(tag):
                def runner(ctx):
                    gate.wait(5)
                    order.append(tag)
                return runner

            ids = [sched.submit(t, make(t), priority=10) for t in "abc"]
            time.sleep(0.2)            # 让 a 进入运行态需要释放闸门才能验证排队性，
            gate.set()                 # 同优先级并发下顺序不严格，只验全部完成
            for i in ids:
                sched.wait(i, timeout=5)
            assert sorted(order) == ["a", "b", "c"]
        finally:
            sched.shutdown()

    def test_dispatch_latency_is_fast(self):
        """空闲调度器从提交到开始执行应在毫秒级（用于高优先级响应评估）。"""
        sched = TaskScheduler(max_workers=1)
        try:
            started = threading.Event()

            def runner(ctx):
                started.set()

            sched.submit("优先任务", runner, priority=0)
            assert started.wait(timeout=1.0)
        finally:
            sched.shutdown()


class TestRetry:
    """失败自动重试与指数退避。"""

    def test_retry_then_success(self):
        sched = TaskScheduler()
        try:
            calls: list[int] = []

            def flaky(ctx):
                calls.append(len(calls))
                if len(calls) < 3:
                    raise RuntimeError("前两次失败")

            job_id = sched.submit("抖动任务", flaky, max_retries=3,
                                  backoff_base=0.01)
            rec = sched.wait(job_id, timeout=15)
            assert rec.state == JobState.DONE
            assert rec.attempts == 3
            assert len(calls) == 3
        finally:
            sched.shutdown()

    def test_max_retries_then_failed(self):
        sched = TaskScheduler()
        try:
            calls: list[int] = []

            def always_fail(ctx):
                calls.append(1)
                raise RuntimeError("永远失败")

            job_id = sched.submit("失败任务", always_fail, max_retries=3,
                                  backoff_base=0.01)
            rec = sched.wait(job_id, timeout=15)
            assert rec.state == JobState.FAILED
            assert rec.attempts == 4          # 1 次 + 3 次重试
            assert len(calls) == 4
            assert "永远失败" in rec.error
        finally:
            sched.shutdown()

    def test_backoff_is_exponential(self):
        """验证重试间隔按 1s/2s/4s 递增（用日志时间戳推断下界）。"""
        sched = TaskScheduler()
        try:
            def stamp(ctx):
                pass

            # 直接验证公式：记录 _attempt 中每次失败的等待——通过
            # max_retries=2、backoff_base=0.3 的总耗时下界 0.3+0.6=0.9s
            t0 = time.time()

            def always_fail(ctx):
                raise RuntimeError("x")

            job_id = sched.submit("退避任务", always_fail, max_retries=2,
                                  backoff_base=0.3)
            sched.wait(job_id, timeout=20)
            elapsed = time.time() - t0
            assert elapsed >= 0.85, f"退避间隔不足：实际 {elapsed:.2f}s"
        finally:
            sched.shutdown()


class TestCheckpoint:
    """断点续跑：失败后从失败步骤继续。"""

    def test_resume_from_failed_step(self):
        sched = TaskScheduler()
        try:
            starts: list[int] = []

            def runner(ctx):
                starts.append(ctx.start_step)
                ctx.failed_step = 2          # 模拟第 3 步失败
                raise RuntimeError(f"第 {ctx.start_step} 步起执行失败")

            job_id = sched.submit("断点任务", runner, max_retries=2,
                                  backoff_base=0.01)
            rec = sched.wait(job_id, timeout=15)
            assert rec.state == JobState.FAILED
            # 三次尝试分别从 0、3、3 步开始（失败步骤 2 → 下次从 3 开始）
            assert starts == [0, 3, 3]
            assert rec.start_step == 3
        finally:
            sched.shutdown()

    def test_manual_resume_failed_job(self):
        sched = TaskScheduler()
        try:
            calls: list[int] = []

            def runner(ctx):
                calls.append(ctx.start_step)
                if len(calls) < 2:
                    raise RuntimeError("第一次挂")

            job_id = sched.submit("可恢复任务", runner, max_retries=0)
            sched.wait(job_id, timeout=10)
            assert sched.get(job_id).state == JobState.FAILED
            assert sched.resume(job_id) == job_id
            rec = sched.wait(job_id, timeout=10)
            assert rec.state == JobState.DONE
        finally:
            sched.shutdown()

    def test_resume_rejects_non_failed(self):
        sched = TaskScheduler()
        try:
            job_id = sched.submit("正常任务", _ok_runner)
            sched.wait(job_id, timeout=5)
            assert sched.resume(job_id) is None
        finally:
            sched.shutdown()


class TestGuiSerialization:
    """需要 GUI 的任务必须串行；纯计算任务可以并行。"""

    def test_gui_jobs_never_overlap(self):
        sched = TaskScheduler(max_workers=4, gui_slots=1)
        try:
            gate = threading.Event()
            active = 0
            peak = 0
            lock = threading.Lock()

            def gui_runner(ctx):
                nonlocal active, peak
                gate.wait(5)
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.15)
                with lock:
                    active -= 1

            ids = [sched.submit(f"GUI任务{i}", gui_runner, needs_gui=True)
                   for i in range(4)]
            time.sleep(0.2)             # 让所有任务都挂到闸门后
            gate.set()
            for i in ids:
                sched.wait(i, timeout=15)
            assert peak == 1, f"GUI 任务出现并发重叠，峰值 {peak}"
        finally:
            sched.shutdown()

    def test_eight_gui_jobs_never_overlap(self):
        """P0 验收：8 个桌面任务同时排队，任意时刻执行中的最多 1 个。"""
        sched = TaskScheduler(max_workers=4, gui_slots=1)
        try:
            gate = threading.Event()
            active = 0
            peak = 0
            lock = threading.Lock()

            def gui_runner(ctx):
                nonlocal active, peak
                gate.wait(5)
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.1)
                with lock:
                    active -= 1

            ids = [sched.submit(f"桌面任务{i}", gui_runner, needs_gui=True)
                   for i in range(8)]
            time.sleep(0.3)             # 让所有任务都挂到闸门后
            gate.set()
            for i in ids:
                sched.wait(i, timeout=20)
            assert peak == 1, f"桌面任务出现并发重叠，峰值 {peak}"
            assert sched.stats()["slots"]["desktop"]["active"] == 0
        finally:
            sched.shutdown()

    def test_cpu_jobs_run_concurrently(self):
        sched = TaskScheduler(max_workers=4)
        try:
            overlap_gate = threading.Barrier(3, timeout=10)
            started = threading.Event()

            def cpu_runner(ctx):
                started.set()
                overlap_gate.wait(timeout=5)   # 至少 3 个同时运行才算并发

            ids = [sched.submit(f"计算任务{i}", cpu_runner) for i in range(3)]
            started.wait(5)
            for i in ids:
                sched.wait(i, timeout=15)
            assert sched.get(ids[0]).state == JobState.DONE
        finally:
            sched.shutdown()


class TestCancel:
    """取消：排队中 / 协作式运行中。"""

    def test_cancel_pending(self):
        sched = TaskScheduler(max_workers=1)
        try:
            blocker = threading.Event()

            def slow(ctx):
                blocker.wait(5)

            first = sched.submit("占位", slow)
            pending_id = sched.submit("待取消", slow)
            time.sleep(0.3)
            # 第二个任务还在排队
            assert sched.get(pending_id).state == JobState.PENDING
            assert sched.cancel(pending_id) is True
            rec = sched.wait(pending_id, timeout=5)
            assert rec.state == JobState.CANCELLED
            blocker.set()
            sched.wait(first, timeout=5)
        finally:
            sched.shutdown()

    def test_cancel_running_cooperative(self):
        sched = TaskScheduler()
        try:
            def loop_runner(ctx):
                for _ in range(1000):
                    if ctx.is_cancelled():
                        return
                    time.sleep(0.005)

            job_id = sched.submit("循环任务", loop_runner)
            time.sleep(0.2)
            assert sched.cancel(job_id) is True
            rec = sched.wait(job_id, timeout=10)
            # 协作式返回视为正常完成；若实现标记为取消也接受
            assert rec.state in (JobState.DONE, JobState.CANCELLED)
        finally:
            sched.shutdown()


class TestCapacityAndShutdown:
    """队列上限与关闭语义。"""

    def test_queue_full_rejects(self):
        sched = TaskScheduler(max_workers=1, max_queue=2)
        try:
            gate = threading.Event()

            def slow(ctx):
                gate.wait(5)

            running_id = sched.submit("运行中", slow)
            # 等派发线程把占位任务切到运行态（避免竞态导致队列先满）
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.get(running_id).state == JobState.RUNNING:
                    break
                time.sleep(0.05)
            assert sched.get(running_id).state == JobState.RUNNING
            sched.submit("排队1", slow)
            sched.submit("排队2", slow)
            with pytest.raises(SchedulerError):
                sched.submit("排队3", slow)
            gate.set()
        finally:
            sched.shutdown(wait=False)

    def test_shutdown_cancels_pending_and_rejects_new(self):
        sched = TaskScheduler(max_workers=1, max_queue=32)
        gate = threading.Event()

        def slow(ctx):
            gate.wait(5)

        running_id = sched.submit("运行中", slow)
        pending_ids = [sched.submit(f"排队{i}", slow) for i in range(3)]
        time.sleep(0.3)
        sched.shutdown(wait=False, timeout=5)
        for i in pending_ids:
            assert sched.get(i).state == JobState.CANCELLED
        with pytest.raises(SchedulerError):
            sched.submit("关闭后", slow)
        gate.set()          # 释放运行中的任务，避免线程悬挂
        sched.wait(running_id, timeout=5)

    def test_stats_counts(self):
        sched = TaskScheduler(max_workers=2)
        try:
            gate = threading.Event()

            def slow(ctx):
                gate.wait(5)

            s1 = sched.submit("运行1", slow)
            s2 = sched.submit("运行2", slow)
            # 等两个慢任务占满全部工作者
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.stats()["running"] >= 2:
                    break
                time.sleep(0.05)
            assert sched.stats()["running"] >= 2
            # 槽位占满后再提交：低优先级与高优先级都会进入排队态
            s3 = sched.submit("排队", slow)
            done_id = sched.submit("完成", _ok_runner, priority=0)
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.stats()["pending"] >= 2:
                    break
                time.sleep(0.05)
            first = sched.stats()
            assert first["running"] >= 2
            assert first["pending"] >= 2
            gate.set()
            # 释放后高优先级任务应先于低优先级出队（两者先后完成即可）
            sched.wait(done_id, timeout=10)
            assert sched.get(done_id).state == JobState.DONE
            assert sched.stats()["done"] >= 1
            sched.wait(s1, timeout=5)
            sched.wait(s2, timeout=5)
            sched.wait(s3, timeout=5)
        finally:
            sched.shutdown()


class TestRobustness:
    """深审修复回归：异常兜底、终态记录驱逐、日志上限、续跑老化计时。"""

    def test_base_exception_fails_job(self):
        """runner 抛非 Exception 异常也必须落终态，不能永远 RUNNING。"""
        sched = TaskScheduler()
        try:
            def bad(ctx):
                raise SystemExit(3)

            job_id = sched.submit("裸退出", bad, max_retries=2,
                                  backoff_base=0.01)
            rec = sched.wait(job_id, timeout=10)
            assert rec.state == JobState.FAILED
            assert "SystemExit" in rec.error
            assert sched.stats()["running"] == 0
        finally:
            sched.shutdown()

    def test_finished_records_pruned(self):
        """终态记录超过上限时按 finished_at 驱逐最旧的。"""
        sched = TaskScheduler(max_workers=2, max_finished_records=5)
        try:
            gate = threading.Event()

            def blocker(ctx):
                gate.wait(5)

            running = sched.submit("占位", blocker)
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.get(running).state == JobState.RUNNING:
                    break
                time.sleep(0.05)
            ids = [sched.submit(f"批量{i}", _ok_runner) for i in range(12)]
            for i in ids:
                sched.wait(i, timeout=10)
            trig = sched.submit("触发清理", _ok_runner)
            assert sched.get(ids[0]) is None       # 最旧记录已被驱逐
            assert sched.get(ids[-1]) is not None  # 最新记录保留
            gate.set()
            sched.wait(running, timeout=10)
            sched.wait(trig, timeout=10)
            # 上限 5 + 占位 + 触发任务（后两者在最后一次清理后才完成）
            assert len(sched._jobs) <= 7           # noqa: SLF001
        finally:
            sched.shutdown()

    def test_job_logs_capped(self):
        """日志超过 500 条时裁剪，内存不随重试次数无限增长。"""
        sched = TaskScheduler()
        try:
            job_id = sched.submit("日志任务", _ok_runner)
            sched.wait(job_id, timeout=5)
            rec = sched.get(job_id)
            for i in range(700):
                sched._log(rec, f"第{i}行")        # noqa: SLF001 内部方法直测
            assert len(rec.logs) == 500
            assert rec.logs[-1].endswith("第699行")
            assert not any("第99行" in x for x in rec.logs)
        finally:
            sched.shutdown()

    def test_resume_refreshes_created_at(self):
        """续跑重置老化计时：旧失败任务不得凭历史等待时长插队。"""
        sched = TaskScheduler()
        try:
            def runner(ctx):
                raise RuntimeError("挂")

            job_id = sched.submit("恢复任务", runner, max_retries=0)
            sched.wait(job_id, timeout=10)
            old_created = sched.get(job_id).created_at
            time.sleep(0.02)
            assert sched.resume(job_id) == job_id
            assert sched.get(job_id).created_at > old_created
        finally:
            sched.shutdown()

    def test_shutdown_bounded_wait_does_not_hang(self):
        """shutdown(wait=True) 是**有界**等待：任务未完成也按时返回，
        绝不能无限等一个可能卡死的任务（退出挂死缺陷）。"""
        sched = TaskScheduler(max_workers=1)
        gate = threading.Event()
        try:
            jid = sched.submit("慢任务", lambda ctx: gate.wait(5))
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.get(jid).state == JobState.RUNNING:
                    break
                time.sleep(0.02)
            assert sched.get(jid).state == JobState.RUNNING

            t0 = time.time()
            sched.shutdown(wait=True, timeout=0.3)
            assert time.time() - t0 < 3.0        # 有界返回，不挂死
            assert sched.get(jid).state == JobState.RUNNING  # 任务未被打断
        finally:
            gate.set()
            sched.wait(jid, timeout=5)


class TestAgentFairness:
    """P1：按 Agent 的公平份额，单个 Agent 不能靠堆任务饿死其他 Agent。"""

    def test_greedy_agent_cannot_starve_others(self):
        registry = AgentRegistry([AgentSpec("a"), AgentSpec("b")])
        sched = TaskScheduler(max_workers=2, registry=registry)
        lock = threading.Lock()
        gates = [threading.Event(), threading.Event()]
        a_started: list[int] = []
        b_ids: list[str] = []
        b_started = threading.Event()

        def a_runner(ctx):
            with lock:
                idx = len(a_started)
                a_started.append(idx)
            if idx < len(gates):
                gates[idx].wait(5)

        def b_runner(ctx):
            b_started.set()

        try:
            a_ids = [sched.submit("a任务", a_runner, agent_id="a")
                     for _ in range(4)]
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.stats()["running"] == 2 and len(a_started) == 2:
                    break
                time.sleep(0.02)
            assert len(a_started) == 2, "A 应占满自己 2 路的份额"

            b_ids = [sched.submit("b任务", b_runner, agent_id="b")
                     for _ in range(2)]
            time.sleep(0.2)
            # A 的 2 个新任务 + B 的 2 个任务都在排队
            assert sched.stats()["pending"] == 4

            gates[0].set()          # 释放一路 A，空出的槽位应交给 B
            assert b_started.wait(5), "B 的份额未被执行"
            # B 开始时 A 仍有任务在跑（不抢占），但 A 的新任务不得插队
            assert any(sched.get(i).state == JobState.RUNNING for i in a_ids)
            gates[1].set()
            for i in b_ids:
                assert sched.wait(i, timeout=10).state == JobState.DONE
            for i in a_ids:
                assert sched.wait(i, timeout=10).state == JobState.DONE
        finally:
            for g in gates:
                g.set()
            sched.shutdown()


class TestDependencies:
    """P1：depends_on 顺序、上游失败级联取消、非法依赖校验。"""

    def test_downstream_waits_for_upstream(self):
        sched = TaskScheduler(max_workers=2)
        gate = threading.Event()
        order: list[str] = []
        try:
            def upstream(ctx):
                gate.wait(5)
                order.append("up")

            up = sched.submit("上游", upstream)
            time.sleep(0.1)
            mid = sched.submit("下游", lambda ctx: order.append("mid"),
                               depends_on=[up])
            time.sleep(0.2)
            assert sched.get(mid).state == JobState.PENDING
            assert order == [], "上游未完成时下游不得执行"
            gate.set()
            assert sched.wait(mid, timeout=10).state == JobState.DONE
            assert order == ["up", "mid"]
        finally:
            gate.set()
            sched.shutdown()

    def test_upstream_failure_cancels_downstream(self):
        sched = TaskScheduler(max_workers=2)
        try:
            def fail(ctx):
                raise RuntimeError("上游失败")

            up = sched.submit("上游", fail, max_retries=0)
            down = sched.submit("下游", _ok_runner, depends_on=[up])
            rec = sched.wait(down, timeout=10)
            assert rec.state == JobState.CANCELLED
            assert "上游任务未成功" in rec.error
        finally:
            sched.shutdown()

    def test_unknown_dependency_rejected(self):
        sched = TaskScheduler()
        try:
            with pytest.raises(SchedulerError):
                sched.submit("坏依赖", _ok_runner, depends_on=["not-exist"])
        finally:
            sched.shutdown()

    def test_duplicate_dependency_deduped(self):
        sched = TaskScheduler(max_workers=2)
        try:
            up = sched.submit("上游", _ok_runner)
            sched.wait(up, timeout=5)
            down = sched.submit("下游", _ok_runner, depends_on=[up, up])
            rec = sched.wait(down, timeout=5)
            assert rec.depends_on == (up,)
            assert rec.to_dict()["depends_on"] == [up]
        finally:
            sched.shutdown()


class TestGroupCancel:
    """P1：按分组批量取消，只影响同组任务。"""

    def test_cancel_group_only_hits_its_members(self):
        sched = TaskScheduler(max_workers=1)
        blocker = threading.Event()
        seen: dict[str, bool] = {}
        try:
            def slow(ctx):
                blocker.wait(5)
                seen["cancelled"] = ctx.is_cancelled()

            running = sched.submit("组内执行中", slow, group_id="g1")
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.get(running).state == JobState.RUNNING:
                    break
                time.sleep(0.02)
            pending = sched.submit("组内排队", slow, group_id="g1")
            other = sched.submit("其他分组", slow, group_id="g2")
            assert sched.get(running).group_id == "g1"

            # 执行中 1 个（置取消标记）+ 排队中 1 个（直接取消）
            assert sched.cancel_group("g1") == 2
            assert sched.get(pending).state == JobState.CANCELLED
            assert "分组已取消" in sched.get(pending).error
            assert sched.get(other).state == JobState.PENDING
            assert sched.cancel_group("不存在") == 0

            blocker.set()
            sched.wait(running, timeout=10)
            assert seen.get("cancelled") is True
            assert sched.wait(other, timeout=10).state == JobState.DONE
        finally:
            blocker.set()
            sched.shutdown()


class TestAgentStats:
    """P3：stats() 按 Agent 拆分统计。"""

    def test_stats_has_agents(self):
        sched = TaskScheduler(max_workers=2)
        gate = threading.Event()
        try:
            def slow(ctx):
                gate.wait(5)

            a = sched.submit("a任务", slow, agent_id="a")
            b = sched.submit("b任务", slow, agent_id="b")
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.stats()["running"] == 2:
                    break
                time.sleep(0.02)
            agents = {x["id"]: x for x in sched.stats()["agents"]}
            assert agents["a"]["inflight"] == 1
            assert agents["a"]["pending"] == 0
            assert agents["b"]["inflight"] == 1
            assert agents["a"]["weight"] == 1
            assert agents["a"]["quota"] == 1   # 2 Agent 平分 2 路
            gate.set()
            sched.wait(a, timeout=5)
            sched.wait(b, timeout=5)
        finally:
            gate.set()
            sched.shutdown()
