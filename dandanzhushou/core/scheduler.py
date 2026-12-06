# -*- coding: utf-8 -*-
"""任务调度中心：并发队列 + 优先级 + 四态跟踪 + 失败重试 + 断点续跑。

纯线程实现（不依赖 Qt），GUI 与本地开放 API 共用同一套调度语义。

设计要点
--------
1. 双层优先级
   - 静态规则层：提交时由调用方给 ``priority``（数值越小越优先），
     例如「用户在当前界面触发的任务」高于「批量/接口提交的任务」；
   - 动态预测层：饥饿老化——任务每在队列中等待 60 秒，有效优先级
     自动提升一级，防止低优先级任务被无限期饿死。
2. 并发模型
   - 并发上限由 ``ResourcePool`` 的**资源租约**控制：计算类 ``CPU``
     默认 4 路、桌面类 ``DESKTOP`` 默认 1 路；
   - ``needs_gui=True`` 的任务（鼠标、键盘、屏幕识别、浏览器内核）
     申请 ``DESKTOP`` 租约：一台电脑只有一个鼠标一块屏，这类任务
     天然串行；租约在派发前原子获取，执行线程结束时释放；
   - 每次尝试派发到独立**守护线程**：进程退出时不被在跑任务挂住
     （ThreadPoolExecutor 的工作线程会在解释器退出时被 join，一个
     长任务就能让整个软件关不掉——这正是当初的退出挂死缺陷）。
3. 四态跟踪：pending / running / done / failed / cancelled（附加态）。
4. 失败自动重试：最多 ``max_retries`` 次（默认 3），间隔指数递增
   ``backoff_base * 2**attempt`` 秒（默认 1s/2s/4s）。
5. 断点续跑：任务函数签名 ``runner(ctx) -> None``，ctx 携带本次尝试的
   起始步骤与失败步骤。某一尝试失败后，下次重试从失败步骤继续，
   而不是从头再来；用户也可对 failed 任务手动 resume。
6. 资源记录：每次尝试记录耗时与进程 RSS 增量（峰值），供审计与
   性能分析使用；内存采样失败时降级为 0，不影响调度。
7. 执行身份与公平份额（P1）：``JobRecord.agent_id`` 记录任务由哪个
   Agent 提交；``AgentRegistry`` 按**活跃 Agent** 的权重把并发容量切成
   各自额度，单个 Agent 无法靠堆任务占满全部槽位；不传身份时统一记
   为 ``default``。
8. 依赖编排（P1）：``depends_on`` 只能引用已提交的任务；上游未完成时
   下游留在队列里等待，上游失败/取消或记录已不存在时下游直接置
   ``CANCELLED`` 并写明原因。
9. 分组取消（P1）：``cancel_group`` 取消同组排队任务，并给执行中的
   同组任务置协作式取消标记。
10. 计划层（P2）：``submit_plan`` 把一组带节点级依赖的任务作为 DAG
    整体提交，返回 ``plan_id`` 供整体查询（``plan_status``）与取消
    （``cancel_group``，组号即 plan_id）；``on_failure="fail_fast"``
    时任一节点失败即中止整组，``"continue"`` 时仅级联取消下游。
"""

from __future__ import annotations

import heapq
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum

from dandanzhushou.core.agents import AgentRegistry
from dandanzhushou.core.artifacts import ArtifactStore
from dandanzhushou.core.resources import Lease, Resource, ResourcePool
from dandanzhushou.security import audit

try:
    import psutil

    _PROC = psutil.Process()

    def _rss_mb() -> float:
        return _PROC.memory_info().rss / 1_048_576

except Exception:  # noqa: BLE001 - psutil 不可用时降级，不影响调度
    psutil = None  # type: ignore[assignment]

    def _rss_mb() -> float:
        return 0.0


# ---------------------------------------------------------------------------
# 状态与数据结构
# ---------------------------------------------------------------------------
class JobState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class JobContext:
    """传给任务函数的上下文，支持协作式取消、断点续跑与产物读写。"""

    start_step: int = 0                     # 本次尝试从第几步开始执行
    failed_step: int = -1                   # 续跑标记：跑器在失败时填「失败步 index 减 1」
                                            # （即最后成功执行的那步；未执行任何步写 -1），
                                            # 调度器下次尝试从 failed_step + 1 开始
    elapsed_s: float = 0.0                  # 本次尝试耗时（秒）
    cancelled: threading.Event = field(
        default_factory=threading.Event)    # 协作式取消标记
    artifacts: object | None = None         # 产物仓库（ArtifactStore），计划节点可用
    plan_id: str = ""                       # 所属计划 ID（单任务提交时为空）
    node_key: str = ""                      # 计划内节点键（单任务提交时为空）

    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()


@dataclass
class JobRecord:
    """任务的完整生命周期记录（线程安全读取）。"""

    id: str
    name: str
    state: str = JobState.PENDING
    priority: int = 100
    needs_gui: bool = False
    agent_id: str = "default"               # 提交该任务的执行身份
    group_id: str = ""                      # 分组标识，供 cancel_group 批量取消
    depends_on: tuple[str, ...] = ()        # 上游任务 ID（全部成功后才可执行）
    node_key: str = ""                      # 所属计划中的节点键（非计划任务为空）
    created_at: float = 0.0
    started_at: float = 0.0
    finished_at: float = 0.0
    attempts: int = 0
    max_retries: int = 3
    error: str = ""
    ok: bool = False
    elapsed_s: float = 0.0
    peak_rss_mb: float = 0.0
    start_step: int = 0                     # 下次执行（或 resume）的起始步骤
    logs: list = field(default_factory=list)
    _lease: Lease | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict:
        return {
            "job_id": self.id, "name": self.name, "state": self.state,
            "priority": self.priority, "needs_gui": self.needs_gui,
            "agent_id": self.agent_id, "group_id": self.group_id,
            "depends_on": list(self.depends_on),
            "created_at": self.created_at, "started_at": self.started_at,
            "finished_at": self.finished_at, "attempts": self.attempts,
            "max_retries": self.max_retries, "error": self.error,
            "ok": self.ok, "elapsed_s": round(self.elapsed_s, 3),
            "peak_rss_mb": round(self.peak_rss_mb, 1),
            "start_step": self.start_step, "logs": list(self.logs[-200:]),
        }


class SchedulerError(RuntimeError):
    """调度器异常（如队列已满、任务不存在）。"""


@dataclass(frozen=True)
class PlanNode:
    """计划（DAG）中的一个节点。

    ``depends_on`` 引用的是**节点键**而不是任务 ID——提交计划时节点
    尚未有任务 ID，由调度器按拓扑序提交后自动映射。
    """

    runner: object                        # runner(ctx) -> None
    name: str = ""                        # 空则回退为节点键
    priority: int = 100
    needs_gui: bool = False
    agent_id: str = "default"
    depends_on: tuple[str, ...] = ()
    max_retries: int = 3
    backoff_base: float = 1.0


@dataclass
class PlanRecord:
    """计划的生命周期记录：节点键 -> 任务 ID 的映射与失败策略。"""

    id: str
    name: str
    on_failure: str = "fail_fast"         # fail_fast / continue
    node_jobs: dict[str, str] = field(default_factory=dict)
    created_at: float = 0.0


# ---------------------------------------------------------------------------
# 调度器本体
# ---------------------------------------------------------------------------
class TaskScheduler:
    """线程安全的任务调度中心。

    ``submit`` 返回任务 ID；任务函数原型 ``runner(ctx: JobContext) -> None``，
    内部抛出的任何异常都被视为执行失败并按重试策略处理。
    """

    def __init__(self, max_workers: int = 4, gui_slots: int = 1,
                 max_queue: int = 256,
                 max_finished_records: int = 100,
                 pool: ResourcePool | None = None,
                 registry: AgentRegistry | None = None) -> None:
        # 8GB 内存约束：并发上限保持轻量；上限 8 个计算并行即可
        self._cpu_max = max(1, min(8, int(max_workers)))
        self._gui_max = max(1, min(2, int(gui_slots)))
        # 资源池可在测试或未来多 Agent 场景注入；默认按上面的槽位参数创建
        self._pool = pool if pool is not None else ResourcePool(
            cpu_slots=self._cpu_max, desktop_slots=self._gui_max)
        # 执行身份注册表：未知 agent_id 首次提交时自动按默认权重注册，
        # 因此调用方不必预先登记即可提交任务
        self._registry = registry if registry is not None else AgentRegistry()
        # 产物仓库：计划节点间传递数据（纯内存，终态计划自动清理）
        self._artifacts = ArtifactStore()
        # 终态记录保留上限：防止长期运行 _jobs 无限增长（8GB 机器敏感）
        self._max_finished = max(1, int(max_finished_records))
        # 槽位不再单独记账：RUNNING 的判定依据是已持有资源租约，
        # 避免计数器与真实占用出现偏差（RUNNING 必须意味着真正在跑）。
        self._max_queue = int(max_queue)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._heap: list[tuple] = []        # (有效优先级, 序号, 任务)
        self._jobs: dict[str, JobRecord] = {}
        self._next_seq = 0
        self._accepting = True
        # 计划层：plan_id -> PlanRecord
        self._plans: dict[str, PlanRecord] = {}
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop, name="ddc-scheduler", daemon=True)
        self._dispatcher.start()

    # ------------------------------------------------------------------
    # 提交与查询
    # ------------------------------------------------------------------
    def submit(self, name: str, runner, *,
               priority: int = 100, needs_gui: bool = False,
               max_retries: int = 3, backoff_base: float = 1.0,
               start_step: int = 0,
               agent_id: str = "default",
               group_id: str = "",
               node_key: str = "",
               depends_on=(),
               on_log=None) -> str:
        """提交任务并返回任务 ID。

        - ``runner(ctx)``：任务函数，断点续跑时用 ``ctx.start_step`` 定位；
        - ``priority``：数值越小越优先（0 = 最高）；
        - ``needs_gui``：含键鼠/屏幕/浏览器步骤必须为 True；
        - ``max_retries``：失败自动重试次数（3 = 共 4 次尝试机会）；
        - ``backoff_base``：重试间隔基数，实际间隔 = base * 2**attempt 秒；
        - ``agent_id``：提交者身份，参与按 Agent 的公平份额分配；
        - ``group_id``：分组标识，可用 :meth:`cancel_group` 批量取消；
        - ``node_key``：所属计划中的节点键（供产物仓库读写）；
        - ``depends_on``：上游任务 ID（必须已提交），全部成功后才放行。
        """
        if not callable(runner):
            raise SchedulerError("runner 必须是可调用对象")
        with self._lock:
            if not self._accepting:
                raise SchedulerError("调度器已关闭")
            # 队列上限只统计「排队中的」任务：已结束的任务记录仅存档，
            # 不占用并发名额，否则长时间运行后新任务会被历史记录堵死
            pending_n = sum(1 for j in self._jobs.values()
                            if j.state == JobState.PENDING)
            if pending_n >= self._max_queue:
                raise SchedulerError(f"任务队列已满（上限 {self._max_queue}）")
            # 依赖只能指向已提交的任务；去重并保持声明顺序
            deps: list[str] = []
            for dep in depends_on or ():
                dep_id = str(dep or "").strip()
                if not dep_id:
                    continue
                if dep_id not in self._jobs:
                    raise SchedulerError(f"依赖的任务不存在：{dep_id}")
                if dep_id not in deps:
                    deps.append(dep_id)
            # 未知身份自动注册（默认权重），保证 agent_id 一定可查
            agent = self._registry.get(agent_id)
            self._next_seq += 1
            job = JobRecord(
                id=uuid.uuid4().hex[:12], name=str(name)[:120],
                priority=int(priority), needs_gui=bool(needs_gui),
                agent_id=agent.id,
                group_id=str(group_id or "")[:64],
                depends_on=tuple(deps),
                node_key=str(node_key or "")[:64],
                max_retries=max(0, int(max_retries)),
                created_at=time.time(), start_step=max(0, int(start_step)))
            job._runner = runner                     # noqa: SLF001 内部字段
            job._backoff_base = max(0.0, float(backoff_base))  # noqa: SLF001
            job._on_log = on_log                     # noqa: SLF001
            job._cancel = threading.Event()          # noqa: SLF001
            self._jobs[job.id] = job
            # 堆元组统一为三元组 (有效优先级, 序号, 任务)，与老化重排一致，
            # 避免派发循环解包时因元组长度不一致而崩溃
            heapq.heappush(self._heap, (job.priority, self._next_seq, job))
            self._prune_finished_unlocked()
            self._cond.notify()
            return job.id

    def submit_plan(self, name: str, nodes: dict[str, PlanNode], *,
                    agent_id: str = "default",
                    on_failure: str = "fail_fast") -> str:
        """提交一个 DAG 计划并返回 plan_id。

        - ``nodes``：节点键 -> PlanNode；节点键在计划内唯一；
        - ``agent_id``：计划默认执行身份，节点未单独指定时继承；
        - ``on_failure``：``"fail_fast"`` 任一节点失败即中止整组；
          ``"continue"`` 仅取消下游，其余节点继续执行。

        节点依赖通过 ``PlanNode.depends_on`` 以节点键声明，提交时按
        拓扑序自动映射为任务级依赖。
        """
        if not nodes:
            raise SchedulerError("计划节点不能为空")
        if on_failure not in ("fail_fast", "continue"):
            raise SchedulerError("on_failure 必须是 fail_fast 或 continue")
        if any(not callable(node.runner) for node in nodes.values()):
            raise SchedulerError("计划中存在不可执行的节点")

        # 校验依赖键存在，并做拓扑排序
        keys = set(nodes)
        for key, node in nodes.items():
            for dep in node.depends_on:
                if dep not in keys:
                    raise SchedulerError(f"节点 {key} 依赖了不存在的节点：{dep}")
        remaining = {k: set(n.depends_on) for k, n in nodes.items()}
        order: list[str] = []
        ready = [k for k, deps in remaining.items() if not deps]
        while ready:
            key = ready.pop()
            order.append(key)
            for k, deps in remaining.items():
                if key in deps:
                    deps.discard(key)
                    if not deps:
                        ready.append(k)
        if len(order) != len(nodes):
            raise SchedulerError("计划存在循环依赖")

        plan_id = uuid.uuid4().hex[:12]
        plan = PlanRecord(
            id=plan_id, name=str(name)[:120], on_failure=on_failure,
            created_at=time.time())
        job_ids: dict[str, str] = {}
        with self._lock:
            # 按拓扑序提交，保证每个节点的依赖已存在；组号即 plan_id，
            # cancel_group(plan_id) 可整体取消整个计划
            for key in order:
                node = nodes[key]
                job_id = self.submit(
                    name=node.name or key,
                    runner=node.runner,
                    priority=node.priority,
                    needs_gui=node.needs_gui,
                    max_retries=node.max_retries,
                    backoff_base=node.backoff_base,
                    agent_id=node.agent_id or agent_id,
                    group_id=plan_id,
                    node_key=key,
                    depends_on=[job_ids[d] for d in node.depends_on])
                job_ids[key] = job_id
                plan.node_jobs[key] = job_id
            self._plans[plan_id] = plan
        audit.record("PLAN_SUBMIT", category=on_failure,
                     ref_digest=audit.digest(plan_id),
                     extra={"task_count": len(nodes),
                            "agent_id": agent_id})
        return plan_id

    def plan_status(self, plan_id: str) -> dict:
        """查询计划状态：各节点任务状态 + 整体状态。

        整体状态规则：
        - ``running``：仍有排队或执行中的节点；
        - ``done``：全部节点成功；
        - ``failed``：任一节点失败；
        - ``cancelled``：无失败但至少一个节点被取消。
        """
        with self._lock:
            plan = self._plans.get(plan_id)
            if plan is None:
                raise SchedulerError(f"计划不存在：{plan_id}")
            nodes: dict[str, dict] = {}
            states: list[str] = []
            for key, job_id in plan.node_jobs.items():
                job = self._jobs.get(job_id)
                if job is None:
                    nodes[key] = {"job_id": job_id, "state": "unknown"}
                    states.append("unknown")
                else:
                    nodes[key] = {
                        "job_id": job_id, "name": job.name,
                        "state": job.state, "ok": job.ok,
                        "error": job.error, "attempts": job.attempts,
                    }
                    states.append(job.state)
            if any(s in (JobState.PENDING, JobState.RUNNING) for s in states):
                overall = "running"
            elif states and all(s == JobState.DONE for s in states):
                overall = "done"
            elif any(s == JobState.FAILED for s in states):
                overall = "failed"
            else:
                overall = "cancelled"
            return {
                "plan_id": plan.id, "name": plan.name,
                "on_failure": plan.on_failure, "state": overall,
                "created_at": plan.created_at, "nodes": nodes,
            }

    def list_plans(self) -> list[dict]:
        """列出全部计划（按创建时间升序）。"""
        with self._lock:
            plans = sorted(self._plans.values(), key=lambda p: p.created_at)
        return [self.plan_status(p.id) for p in plans]

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self, state: str | None = None) -> list[dict]:
        with self._lock:
            jobs = list(self._jobs.values())
        out = sorted(jobs, key=lambda j: j.created_at)
        if state:
            out = [j for j in out if j.state == state]
        return [j.to_dict() for j in out]

    def stats(self) -> dict:
        """实时调度统计（供监控仪表盘显示）。"""
        with self._lock:
            running = self._running_unlocked()
            inflight = self._agent_inflight_unlocked()
            active_agents = self._active_agent_ids_unlocked(inflight)
            agents = []
            for agent_id in sorted(active_agents):
                spec = self._registry.get(agent_id)
                jobs = [j for j in self._jobs.values() if j.agent_id == agent_id]
                agents.append({
                    "id": agent_id, "name": spec.name,
                    "weight": spec.weight,
                    "inflight": inflight.get(agent_id, 0),
                    "pending": sum(1 for j in jobs
                                   if j.state == JobState.PENDING),
                    "done": sum(1 for j in jobs
                                if j.state == JobState.DONE),
                    "failed": sum(1 for j in jobs
                                  if j.state == JobState.FAILED),
                    "quota": self._registry.quota(
                        agent_id, self._cpu_max, active_agents),
                })
            return {
                "pending": sum(1 for j in self._jobs.values()
                               if j.state == JobState.PENDING),
                "running": running,
                "gpu_io": 0,  # 占位：本系统无 GPU
                "done": sum(1 for j in self._jobs.values()
                            if j.state == JobState.DONE),
                "failed": sum(1 for j in self._jobs.values()
                              if j.state == JobState.FAILED),
                # 资源占用快照：桌面恒 ≤1，CPU 最多 max_workers 路
                "slots": self._pool.snapshot(),
                # P3 安全观测：按 Agent 拆分运行/排队/完成/失败
                "agents": agents,
            }

    def wait(self, job_id: str, timeout: float | None = None) -> JobRecord:
        """阻塞等待任务进入终态（done/failed/cancelled）。"""
        deadline = None if timeout is None else time.time() + timeout
        with self._cond:
            while True:
                job = self._jobs.get(job_id)
                if job is None:
                    raise SchedulerError(f"任务不存在：{job_id}")
                if job.state in (JobState.DONE, JobState.FAILED,
                                 JobState.CANCELLED):
                    return job
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        return job
                    self._cond.wait(remaining)

    def cancel(self, job_id: str) -> bool:
        """取消任务：排队中的直接取消；执行中的置协作式取消标记。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.state == JobState.PENDING:
                job.state = JobState.CANCELLED
                job.finished_at = time.time()
                self._cond.notify_all()
                return True
            if job.state == JobState.RUNNING:
                job._cancel.set()               # noqa: SLF001
                return True
            return False

    def cancel_group(self, group_id: str) -> int:
        """取消同一分组的全部任务，返回受影响的任务数。

        排队中的立即置 ``CANCELLED``；执行中的只置协作式取消标记，
        由 runner 自己检查 ``ctx.is_cancelled()`` 决定何时退出。
        """
        key = str(group_id or "").strip()
        if not key:
            return 0
        affected = 0
        with self._lock:
            for job in self._jobs.values():
                if job.group_id != key:
                    continue
                if job.state == JobState.PENDING:
                    job.state = JobState.CANCELLED
                    job.error = "所属分组已取消"
                    job.finished_at = time.time()
                    affected += 1
                elif job.state == JobState.RUNNING:
                    job._cancel.set()           # noqa: SLF001
                    affected += 1
            if affected and key in self._plans:
                audit.record("PLAN_CANCEL", category="manual",
                             ref_digest=audit.digest(key),
                             extra={"task_count": affected})
            self._cond.notify_all()
        return affected

    def resume(self, job_id: str) -> str | None:
        """手动续跑一个已失败的任务（保留原 ID 记录，从头排队）。"""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != JobState.FAILED:
                return None
            if not self._accepting:
                raise SchedulerError("调度器已关闭")
            job.state = JobState.PENDING
            job.error = ""
            # 重置老化计时：避免旧任务凭历史等待时长在恢复瞬间插队
            job.created_at = time.time()
            self._next_seq += 1
            heapq.heappush(self._heap, (job.priority, self._next_seq, job))
            self._cond.notify()          # 唤醒派发线程（可能正在等槽位）
            return job_id

    def shutdown(self, wait: bool = True, timeout: float = 10.0) -> None:
        """停止接收新任务；排队任务取消，执行中的按需等待收尾。

        ``wait=True`` 时对执行中任务做**有界**等待（上限 ``timeout`` 秒）：
        超时后任务仍在守护线程里继续跑，但不再阻止调用方/进程继续——
        绝不能无限等一个可能卡死的任务。
        """
        with self._lock:
            self._accepting = False
            for job in self._jobs.values():
                if job.state == JobState.PENDING:
                    job.state = JobState.CANCELLED
                    job.finished_at = time.time()
            self._cond.notify_all()
        self._dispatcher.join(timeout=2.0)
        if not wait:
            return
        deadline = time.time() + max(0.0, float(timeout))
        while True:
            with self._cond:
                if self._running_unlocked() == 0:
                    return
                remaining = deadline - time.time()
                if remaining <= 0:
                    return
                # 任务收尾会 notify_all，这里被唤醒后复查
                self._cond.wait(min(0.1, remaining))

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    def _maybe_fail_fast_unlocked(self, job: JobRecord) -> None:
        """失败快速传播：fail_fast 组的任一任务失败，取消同组其他任务。"""
        if not job.group_id:
            return
        plan = self._plans.get(job.group_id)
        if plan is None or plan.on_failure != "fail_fast":
            return
        for other in self._jobs.values():
            if other.group_id != job.group_id or other.id == job.id:
                continue
            if other.state == JobState.PENDING:
                other.state = JobState.CANCELLED
                other.error = f"同组任务 {job.name} 失败，计划已中止"
                other.finished_at = time.time()
            elif other.state == JobState.RUNNING:
                other._cancel.set()             # noqa: SLF001
        audit.record("PLAN_FAIL_FAST", category="cancel",
                     ref_digest=audit.digest(job.group_id),
                     extra={"agent_id": job.agent_id,
                            "error": job.error[:120]})
        self._cond.notify_all()

    def _running_unlocked(self) -> int:
        return sum(1 for j in self._jobs.values()
                   if j.state == JobState.RUNNING)

    def _agent_inflight_unlocked(self) -> dict[str, int]:
        """统计每个 Agent 当前在飞（RUNNING）的任务数（调用方须持锁）。"""
        counts: dict[str, int] = {}
        for job in self._jobs.values():
            if job.state == JobState.RUNNING:
                counts[job.agent_id] = counts.get(job.agent_id, 0) + 1
        return counts

    def _active_agent_ids_unlocked(self, inflight: dict[str, int]) -> set[str]:
        """活跃 Agent = 有排队或执行中任务的提交身份（调用方须持锁）。

        只有活跃身份参与公平份额的分母，否则长期空闲的 ``default``
        会稀释正在干活的 Agent 的额度。
        """
        ids = set(inflight)
        for job in self._jobs.values():
            if job.state == JobState.PENDING:
                ids.add(job.agent_id)
        return ids

    def _deps_status_unlocked(self, job: JobRecord) -> str:
        """判定依赖状态：ready / waiting / blocked（调用方须持锁）。

        - ``ready``：全部上游已 DONE；
        - ``waiting``：存在未完成的上游（排队或执行中）；
        - ``blocked``：任一上游失败/取消，或记录已被驱逐——永远不可能满足。
        """
        for dep_id in job.depends_on:
            dep = self._jobs.get(dep_id)
            if dep is None:
                return "blocked"
            if dep.state == JobState.DONE:
                continue
            if dep.state in (JobState.FAILED, JobState.CANCELLED):
                return "blocked"
            return "waiting"
        return "ready"

    def _prune_finished_unlocked(self) -> None:
        """驱逐最旧的终态任务记录（调用方须持锁）。

        只清理 done/failed/cancelled，长期运行时 ``_jobs`` 不再无限增长；
        被驱逐的 job_id 之后 get/wait 一律视为不存在。排队/执行中的记录
        不受影响；堆中残留的失效引用会在派发循环的下一次老化清扫时丢弃。
        同时清理已无关联任务记录的计划，避免 ``_plans`` 无限增长。
        """
        finished = [j for j in self._jobs.values()
                    if j.state in (JobState.DONE, JobState.FAILED,
                                   JobState.CANCELLED)]
        if len(finished) <= self._max_finished and not self._plans:
            return
        finished.sort(key=lambda j: j.finished_at, reverse=True)
        for j in finished[self._max_finished:]:
            self._jobs.pop(j.id, None)
        # 清理已无任务记录的计划，并顺带清理其产物
        if self._plans:
            alive_jobs = set(self._jobs)
            dead_plans = [pid for pid, plan in self._plans.items()
                          if not any(jid in alive_jobs
                                     for jid in plan.node_jobs.values())]
            for pid in dead_plans:
                self._artifacts.clear_plan(pid)
                del self._plans[pid]

    def _dispatch_loop(self) -> None:
        """派发循环：饥饿老化后取「有槽位的最优任务」，交给执行池。"""
        while True:
            with self._cond:
                while self._heap and not self._accepting:
                    job = self._heap[0][2]
                    if job.state == JobState.PENDING:
                        job.state = JobState.CANCELLED
                        job.finished_at = time.time()
                    heapq.heappop(self._heap)
                if not self._heap:
                    if not self._accepting:
                        return
                    self._cond.wait()
                    continue
                # 饥饿老化：等待每满 60 秒，有效优先级提升一级；重排后
                # 从堆顶开始找第一个有可用槽位的任务（pop + 暂存 + 还原）
                now = time.time()
                entries: list[tuple] = []
                while self._heap:
                    _, seq, job = heapq.heappop(self._heap)
                    if job.state != JobState.PENDING:
                        continue
                    waited = int(max(0.0, now - job.created_at) // 60)
                    entries.append((job.priority - waited * 15, seq, job))
                if not entries:
                    # 堆中全是已取消任务：清空后继续等待新任务
                    self._cond.wait()
                    continue
                for item in entries:
                    heapq.heappush(self._heap, item)
                # 公平份额：只在活跃 Agent 之间按权重切分并发容量，
                # 防止单个 Agent 靠堆任务把槽位全部占满
                inflight = self._agent_inflight_unlocked()
                active_agents = self._active_agent_ids_unlocked(inflight)
                quotas: dict[str, int] = {}
                chosen: tuple | None = None
                stash: list[tuple] = []
                lease: Lease | None = None
                blocked_any = False
                while self._heap:
                    item = heapq.heappop(self._heap)
                    candidate = item[2]
                    if candidate.state != JobState.PENDING:
                        continue
                    # 依赖优先于资源：上游没成功，下游连占资源的资格都没有
                    dep_status = self._deps_status_unlocked(candidate)
                    if dep_status == "blocked":
                        candidate.state = JobState.CANCELLED
                        candidate.error = "上游任务未成功，依赖无法满足"
                        candidate.finished_at = time.time()
                        blocked_any = True
                        if candidate.group_id and \
                                candidate.group_id in self._plans:
                            audit.record("PLAN_DEP_BLOCKED",
                                         category="cascade",
                                         ref_digest=audit.digest(
                                             candidate.group_id),
                                         extra={"agent_id": candidate.agent_id,
                                                "error": "上游任务未成功"})
                        continue
                    if dep_status == "waiting":
                        stash.append(item)
                        continue
                    quota = quotas.get(candidate.agent_id)
                    if quota is None:
                        quota = self._registry.quota(
                            candidate.agent_id, self._cpu_max, active_agents)
                        quotas[candidate.agent_id] = quota
                    if inflight.get(candidate.agent_id, 0) >= quota:
                        stash.append(item)      # 该 Agent 份额已满，换下一个
                        continue
                    # 原子获取资源：拿不到就继续看下一个候选，绝不部分占用
                    lease = self._pool.try_acquire(
                        candidate.id, self._resources_for(candidate))
                    if lease is not None:
                        chosen = item
                        break
                    stash.append(item)
                for item in stash:
                    heapq.heappush(self._heap, item)
                if blocked_any:
                    # 下游置 CANCELLED 后必须唤醒 wait()/wait 的调用方
                    self._cond.notify_all()
                if chosen is None:
                    # 资源不足：等租约释放或新任务到来
                    self._cond.wait()
                    continue
                _, _, job = chosen
                job._lease = lease
                job.state = JobState.RUNNING
                job.started_at = time.time()
                self._cond.notify_all()
            target_kind = "gui" if job.needs_gui else "cpu"
            try:
                # 守护线程按尝试派发：并发上限由资源租约保证，
                # 线程本身不阻止进程退出（解释器退出不再 join 在跑任务）。
                # 租约按值传给线程：即使任务在收尾瞬间被 resume 并重新
                # 派发，旧线程也只归还自己那一份，不会误释放新租约。
                threading.Thread(target=self._attempt, args=(job, lease),
                                 name=f"ddc-{target_kind}",
                                 daemon=True).start()
            except RuntimeError:
                # 解释器正在退出、无法创建新线程：回置终态并归还租约
                with self._lock:
                    job.state = JobState.FAILED
                    job.error = "调度器已关闭"
                    job.finished_at = time.time()
                    self._release_lease_unlocked(job, lease)

    # ------------------------------------------------------------------
    # 资源租约：保证「RUNNING = 真正在执行」
    # ------------------------------------------------------------------
    @staticmethod
    def _resources_for(job: JobRecord) -> frozenset[Resource]:
        """把任务需求映射到资源集合。

        GUI 任务只申请桌面租约，计算任务只申请 CPU 租约：两类资源互不
        重叠，桌面串行不会挤占计算并发，反之亦然。
        """
        return frozenset({Resource.DESKTOP if job.needs_gui else Resource.CPU})

    def _release_lease_unlocked(self, job: JobRecord,
                                lease: Lease | None) -> None:
        """归还指定租约（调用方须持调度锁；重复调用安全）。

        只清理 ``job._lease`` 中与本次租约相同的那一份：任务可能在旧线程
        收尾前被 resume 并拿到新租约，不能把新租约一并释放。
        """
        self._pool.release(lease)
        if job._lease is lease:
            job._lease = None
        self._cond.notify_all()

    def _attempt(self, job: JobRecord, lease: Lease | None) -> None:
        """单次尝试：执行 runner，失败按指数退避重试，断点续跑。

        无论成功/失败/取消，结束时都必须归还本次资源租约并唤醒派发循环。
        """
        try:
            self._attempt_inner(job)
        except BaseException as exc:  # noqa: BLE001 - 兜底非 Exception 异常
            # SystemExit/KeyboardInterrupt 等穿透 _attempt_inner 时也必须落
            # 终态，否则任务永远停在 RUNNING，wait() 会永久挂起。
            with self._lock:
                if job.state == JobState.RUNNING:
                    job.state = JobState.FAILED
                    job.error = f"未捕获异常：{type(exc).__name__}: {exc}"[:500]
                    job.finished_at = time.time()
                    self._maybe_fail_fast_unlocked(job)
                    self._cond.notify_all()
            self._log(job, f"任务因未捕获异常终止：{type(exc).__name__}")
        finally:
            with self._lock:
                self._release_lease_unlocked(job, lease)

    def _attempt_inner(self, job: JobRecord) -> None:
        last_error = ""
        attempt = 0
        while attempt <= job.max_retries:
            if job._cancel.is_set():                    # noqa: SLF001
                break
            ctx = JobContext(start_step=job.start_step,
                             cancelled=job._cancel,     # noqa: SLF001
                             artifacts=self._artifacts,
                             plan_id=job.group_id,
                             node_key=job.node_key)
            rss_before = _rss_mb()
            started = time.time()
            try:
                job._runner(ctx)                        # noqa: SLF001
                ctx.elapsed_s = time.time() - started
                self._finish(job, ok=True, attempt=attempt,
                             rss_before=rss_before, elapsed=ctx.elapsed_s)
                return
            except Exception as exc:  # noqa: BLE001 - 任务异常统一走重试
                ctx.elapsed_s = time.time() - started
                job.start_step = max(job.start_step, ctx.failed_step + 1
                                     if ctx.failed_step >= 0
                                     else job.start_step)
                last_error = str(exc)[:500]
                job.attempts = attempt + 1
                job.peak_rss_mb = max(job.peak_rss_mb,
                                      _rss_mb() - rss_before)
                self._log(job, f"第 {attempt + 1} 次尝试失败：{last_error}")
                if attempt >= job.max_retries:
                    break
                backoff = job._backoff_base * (2 ** attempt)  # noqa: SLF001
                with self._lock:
                    if job._cancel.is_set():            # noqa: SLF001
                        break
                if backoff > 0:
                    # 分段睡眠：支持取消时立即醒来
                    end = time.time() + backoff
                    while time.time() < end:
                        if job._cancel.is_set():        # noqa: SLF001
                            break
                        time.sleep(min(0.1, end - time.time()))
                attempt += 1
        if job._cancel.is_set():                        # noqa: SLF001
            with self._lock:
                job.state = JobState.CANCELLED
                job.error = last_error
                job.finished_at = time.time()
                self._cond.notify_all()
            return
        with self._lock:
            job.state = JobState.FAILED
            job.error = last_error
            job.finished_at = time.time()
            self._maybe_fail_fast_unlocked(job)
            self._cond.notify_all()

    def _finish(self, job: JobRecord, ok: bool, attempt: int,
                rss_before: float, elapsed: float) -> None:
        with self._lock:
            job.state = JobState.DONE if ok else JobState.FAILED
            job.ok = ok
            job.attempts = attempt + 1
            job.elapsed_s = elapsed
            job.finished_at = time.time()
            rss_peak = _rss_mb() - rss_before
            job.peak_rss_mb = max(job.peak_rss_mb, rss_peak)
            self._cond.notify_all()

    def _log(self, job: JobRecord, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {message}"
        with self._lock:
            job.logs.append(line)
            if len(job.logs) > 500:      # 内存上限：超出即裁剪
                del job.logs[:-500]
        if job._on_log is not None:                     # noqa: SLF001
            try:
                job._on_log(line)                       # noqa: SLF001
            except Exception:  # noqa: BLE001 - 回调异常不干扰调度
                pass

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting