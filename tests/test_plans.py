# -*- coding: utf-8 -*-
"""P2 计划层单元测试：DAG 提交、拓扑顺序、失败策略、计划状态查询。"""
import threading
import time

import pytest

from dandanzhushou.core.scheduler import (
    JobState,
    PlanNode,
    SchedulerError,
    TaskScheduler,
)


def _ok(ctx):
    ctx.failed_step = 0


class TestSubmitPlan:
    """计划提交与拓扑顺序。"""

    def test_dag_runs_in_dependency_order(self):
        sched = TaskScheduler(max_workers=2)
        order: list[str] = []
        lock = threading.Lock()

        def make(tag):
            def runner(ctx):
                with lock:
                    order.append(tag)
            return runner

        try:
            plan_id = sched.submit_plan("测试计划", {
                "a": PlanNode(runner=make("a")),
                "b": PlanNode(runner=make("b"), depends_on=("a",)),
                "c": PlanNode(runner=make("c")),
            })
            # 等待全部完成
            deadline = time.time() + 10
            while time.time() < deadline:
                st = sched.plan_status(plan_id)
                if st["state"] == "done":
                    break
                time.sleep(0.05)
            st = sched.plan_status(plan_id)
            assert st["state"] == "done"
            assert len(st["nodes"]) == 3
            assert st["nodes"]["a"]["job_id"] != st["nodes"]["b"]["job_id"]
            assert order.index("a") < order.index("b"), "b 必须在 a 之后执行"
        finally:
            sched.shutdown()

    def test_unknown_dependency_rejected(self):
        sched = TaskScheduler()
        try:
            with pytest.raises(SchedulerError):
                sched.submit_plan("坏依赖", {
                    "a": PlanNode(runner=_ok, depends_on=("ghost",)),
                })
        finally:
            sched.shutdown()

    def test_cycle_rejected(self):
        sched = TaskScheduler()
        try:
            with pytest.raises(SchedulerError):
                sched.submit_plan("循环", {
                    "a": PlanNode(runner=_ok, depends_on=("b",)),
                    "b": PlanNode(runner=_ok, depends_on=("a",)),
                })
            with pytest.raises(SchedulerError):
                sched.submit_plan("自循环", {
                    "a": PlanNode(runner=_ok, depends_on=("a",)),
                })
        finally:
            sched.shutdown()

    def test_invalid_plan_rejected(self):
        sched = TaskScheduler()
        try:
            with pytest.raises(SchedulerError):
                sched.submit_plan("空计划", {})
            with pytest.raises(SchedulerError):
                sched.submit_plan("坏策略", {"a": PlanNode(runner=_ok)},
                                  on_failure="unknown")
            with pytest.raises(SchedulerError):
                sched.submit_plan("坏节点", {"a": PlanNode(runner=None)})
        finally:
            sched.shutdown()

    def test_plan_status_unknown_raises(self):
        sched = TaskScheduler()
        try:
            with pytest.raises(SchedulerError):
                sched.plan_status("nope")
        finally:
            sched.shutdown()


class TestFailFast:
    """fail_fast：任一节点失败即中止整组。"""

    def test_failure_cancels_siblings(self):
        sched = TaskScheduler(max_workers=1)
        try:
            def fail(ctx):
                raise RuntimeError("炸")

            plan_id = sched.submit_plan("快速失败", {
                "a": PlanNode(runner=fail, priority=0, max_retries=0),
                "b": PlanNode(runner=_ok, depends_on=("a",)),
                "c": PlanNode(runner=_ok, priority=100),
            }, on_failure="fail_fast")

            deadline = time.time() + 10
            while time.time() < deadline:
                st = sched.plan_status(plan_id)
                if st["state"] in ("failed", "cancelled"):
                    break
                time.sleep(0.05)
            st = sched.plan_status(plan_id)
            assert st["state"] == "failed"
            assert st["nodes"]["a"]["state"] == JobState.FAILED
            assert st["nodes"]["b"]["state"] == JobState.CANCELLED
            assert st["nodes"]["c"]["state"] == JobState.CANCELLED
            assert "计划已中止" in st["nodes"]["b"]["error"]
            assert "计划已中止" in st["nodes"]["c"]["error"]
        finally:
            sched.shutdown()


class TestContinue:
    """continue：失败仅取消下游，兄弟节点继续。"""

    def test_sibling_survives_failure(self):
        sched = TaskScheduler(max_workers=1)
        try:
            def fail(ctx):
                raise RuntimeError("炸")

            plan_id = sched.submit_plan("继续执行", {
                "a": PlanNode(runner=fail, priority=0, max_retries=0),
                "b": PlanNode(runner=_ok, depends_on=("a",)),
                "c": PlanNode(runner=_ok, priority=100),
            }, on_failure="continue")

            deadline = time.time() + 10
            while time.time() < deadline:
                st = sched.plan_status(plan_id)
                if st["state"] in ("failed", "done", "cancelled"):
                    break
                time.sleep(0.05)
            st = sched.plan_status(plan_id)
            assert st["state"] == "failed"
            assert st["nodes"]["a"]["state"] == JobState.FAILED
            assert st["nodes"]["b"]["state"] == JobState.CANCELLED
            assert st["nodes"]["c"]["state"] == JobState.DONE
        finally:
            sched.shutdown()


class TestPlanCancel:
    """整体取消：cancel_group(plan_id) 影响全组。"""

    def test_cancel_group_cancels_plan(self):
        sched = TaskScheduler(max_workers=1)
        blocker = threading.Event()
        try:
            def slow(ctx):
                blocker.wait(5)

            plan_id = sched.submit_plan("取消计划", {
                "a": PlanNode(runner=slow),
                "b": PlanNode(runner=_ok, depends_on=("a",)),
            })
            deadline = time.time() + 5
            while time.time() < deadline:
                if sched.plan_status(plan_id)["nodes"]["a"]["state"] == \
                        JobState.RUNNING:
                    break
                time.sleep(0.02)
            assert sched.cancel_group(plan_id) == 2
            st = sched.plan_status(plan_id)
            assert st["nodes"]["b"]["state"] == JobState.CANCELLED
            blocker.set()
            deadline = time.time() + 10
            while time.time() < deadline:
                st = sched.plan_status(plan_id)
                if st["state"] in ("cancelled", "done"):
                    break
                time.sleep(0.05)
            assert sched.plan_status(plan_id)["state"] == "cancelled"
        finally:
            blocker.set()
            sched.shutdown()


class TestPlanArtifacts:
    """P3：计划节点间产物传递。"""

    def test_upstream_puts_downstream_gets(self):
        sched = TaskScheduler(max_workers=2)
        results: dict[str, str] = {}
        try:
            def producer(ctx):
                ctx.artifacts.put(ctx.plan_id, ctx.node_key,
                                  "output", "hello-from-a")

            def consumer(ctx):
                results["b"] = ctx.artifacts.get(ctx.plan_id, "a", "output")

            plan_id = sched.submit_plan("产物传递", {
                "a": PlanNode(runner=producer),
                "b": PlanNode(runner=consumer, depends_on=("a",)),
            })
            deadline = time.time() + 10
            while time.time() < deadline:
                if sched.plan_status(plan_id)["state"] == "done":
                    break
                time.sleep(0.05)
            assert results.get("b") == "hello-from-a"
        finally:
            sched.shutdown()

