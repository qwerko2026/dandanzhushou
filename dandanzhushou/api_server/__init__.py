# -*- coding: utf-8 -*-
"""本地 RESTful API 服务（FastAPI + uvicorn，可后台线程运行）。"""
from __future__ import annotations

import hmac
import math
import secrets
import threading
import time

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from dandanzhushou import __version__
from dandanzhushou.ai.engine import AIEngine
from dandanzhushou.api_server.alipay_bridge import AlipayBridge, install_cors
from dandanzhushou.config import Settings
from dandanzhushou.core import Task, storage
from dandanzhushou.core.engine import TaskEngine, scan_credential_refs
from dandanzhushou.core.scheduler import JobContext, JobState, TaskScheduler
from dandanzhushou.security import audit
from dandanzhushou.security.certs import build_tls13_ssl_context

API_PREFIX = "/api/v1"


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------
class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


class TaskIn(BaseModel):
    name: str
    description: str = ""
    steps: list[dict] = Field(default_factory=list)


class RateLimiter:
    """令牌桶限流器。

    以固定速率补充令牌（rate_per_min 次/分钟），桶容量上限为 burst。
    突发请求可在桶满时一次性放行 burst 个，随后按速率匀速恢复。
    """

    def __init__(self, rate_per_min: float = 120, burst: int = 40) -> None:
        self._rate = max(0.0, float(rate_per_min)) / 60.0   # 每秒补充令牌数
        self._burst = max(0.0, float(burst))
        self._tokens = self._burst
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def take(self) -> bool:
        """尝试取一枚令牌：桶内有余量返回 True，超限返回 False。"""
        with self._lock:
            now = time.monotonic()
            self._tokens = min(self._burst,
                               self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False

    def retry_after(self) -> float:
        """距离下一枚令牌到账所需的秒数（未满一枚也折算进去）。"""
        with self._lock:
            now = time.monotonic()
            tokens = min(self._burst,
                         self._tokens + (now - self._last) * self._rate)
            if tokens >= 1.0:
                return 0.0
            return (1.0 - tokens) / self._rate


class ApiServer:
    """在后台线程中运行的本地 API 服务。"""

    def __init__(self, settings: Settings, ai_engine: AIEngine,
                 rate_per_min: float = 120, burst: int = 40,
                 backoff_base: float = 1.0) -> None:
        self.settings = settings
        self.ai = ai_engine
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        # 任务执行统一走调度中心，懒创建；job_id -> task_id 映射用于状态回读
        self._scheduler: TaskScheduler | None = None
        self._job_task: dict[str, str] = {}
        # 退养的旧调度器：stop() 时其中可能仍有执行中的任务（守护线程继续跑），
        # 直接丢弃会让这些任务从此查不到状态。保底可查，全部收尾后自动清出。
        self._old_schedulers: list[TaskScheduler] = []
        self._backoff_base = backoff_base
        self._limiter = RateLimiter(rate_per_min=rate_per_min, burst=burst)
        # 服务一旦跑起来就固定绑在当时的 host/port 上，之后即使改了设置也
        # 不迁移。base_url() 必须如实返回真正生效的地址，否则状态栏会显示
        # 一个并不存在的新地址（2026-10-17 审计发现）。
        self._bound_url = ""
        if not settings.api_token:
            settings.api_token = secrets.token_urlsafe(32)
            settings.save()
        self.app = self._build_app()

    # ------------------------------------------------------------------
    def _auth(self, cred: HTTPAuthorizationCredentials = Depends(HTTPBearer())) -> None:
        if not hmac.compare_digest(cred.credentials, self.settings.api_token):
            audit.record("API_DENIED", category="bad_token")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="无效的访问令牌")
        audit.record("API_CALL", category="authenticated")

    def _build_app(self) -> FastAPI:
        app = FastAPI(
            title="蛋蛋助手 本地 API",
            version=__version__,
            description=(
                "本地自动化开放接口。默认仅监听 127.0.0.1，使用 Bearer Token 认证，"
                "启用 TLS 后强制 TLS 1.3。\n\n"
                "注意：浏览器自动化步骤依赖 GUI 内核，通过 API 触发的任务如含网页步骤"
                "将被拒绝（409），请在客户端界面内执行。"
            ),
            openapi_tags=[
                {"name": "v1", "description": "v1 接口（历史版本，行为与 v2 一致）"},
                {"name": "v2", "description": "v2 为当前稳定版本，与 v1 行为一致"},
            ],
        )

        @app.middleware("http")
        async def _rate_limit(request: Request, call_next):
            # 仅对 /api/ 前缀的请求限流，避免影响文档/静态资源
            if request.url.path.startswith("/api/"):
                if not self._limiter.take():
                    audit.record("API_RATE_LIMITED", category="api")
                    retry = max(1, int(math.ceil(self._limiter.retry_after())))
                    return JSONResponse(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        content={"detail": "请求过于频繁，请稍后再试",
                                 "retry_after": retry})
            return await call_next(request)

        # 网页版（QMuse 发布的 https 页面）需要跨域访问本机回环：
        # 只放行官方发布域名与本机开发端口，且只开放 Authorization 头
        install_cors(app)

        v1 = APIRouter()
        self._register_routes(v1)
        app.include_router(v1, prefix="/api/v1", tags=["v1"])

        v2 = APIRouter()
        self._register_routes(v2)
        app.include_router(v2, prefix="/api/v2", tags=["v2"])
        return app

    def _register_routes(self, router: APIRouter) -> None:
        """把全部路由挂到指定 router 上（无前缀，由 include_router 加 /api/vN）。"""

        @router.get("/health", tags=["系统"], summary="健康检查（无需认证）")
        def health() -> dict:
            return {"status": "ok", "app": "蛋蛋助手", "version": __version__,
                    "tls": self.settings.api_tls, "time": int(time.time())}

        @router.get("/tasks", tags=["任务"], dependencies=[Depends(self._auth)],
                    summary="列出全部任务")
        def list_tasks() -> dict:
            tasks = storage.load_all_tasks()
            return {"count": len(tasks),
                    "tasks": [{"id": t.id, "name": t.name,
                               "description": t.description,
                               "step_count": len(t.steps)} for t in tasks]}

        @router.get("/tasks/{task_id}", tags=["任务"],
                    dependencies=[Depends(self._auth)], summary="获取任务详情")
        def get_task(task_id: str) -> dict:
            try:
                t = storage.load_task(task_id)
            except KeyError:
                raise HTTPException(404, "任务不存在")
            return t.to_dict()

        @router.post("/tasks", tags=["任务"],
                     dependencies=[Depends(self._auth)], summary="新建任务")
        def create_task(payload: TaskIn) -> dict:
            from dandanzhushou.core import Step
            try:
                steps = [Step.from_dict(s) for s in payload.steps]
            except (KeyError, TypeError) as exc:
                raise HTTPException(400, f"步骤定义无效：{exc}")
            task = Task(name=payload.name, description=payload.description, steps=steps)
            storage.save_task(task)
            return {"id": task.id, "task": task.to_dict()}

        @router.delete("/tasks/{task_id}", tags=["任务"],
                       dependencies=[Depends(self._auth)], summary="删除任务")
        def remove_task(task_id: str) -> dict:
            storage.delete_task(task_id)
            return {"deleted": task_id}

        @router.post("/chat", tags=["AI"],
                     dependencies=[Depends(self._auth)],
                     summary="自然语言规划任务（受合规闸与 AI 开关约束）")
        def chat(payload: ChatIn) -> dict:
            resp = self.ai.ask(payload.message)
            return {
                "blocked": resp.blocked,
                "backend": resp.backend,
                "need_confirm": resp.need_confirm,
                # 三态自主决策：act=任务可执行；clarify=需用户补充（question/options）；
                # advise=手动操作建议（advice），此时 task 恒为 null
                "decision": resp.decision,
                "assumptions": resp.assumptions,
                "question": resp.question,
                "options": resp.options,
                "advice": resp.advice,
                "risk_actions": resp.risk_actions,
                "reply": resp.text,
                "task": resp.task.to_dict() if resp.task else None,
            }

        @router.post("/tasks/{task_id}/run", tags=["执行"],
                     dependencies=[Depends(self._auth)], summary="异步执行任务")
        def run_task(task_id: str) -> dict:
            try:
                task = storage.load_task(task_id)
            except KeyError:
                raise HTTPException(404, "任务不存在")
            if any(s.type.startswith("web_") and s.enabled for s in task.steps):
                raise HTTPException(409, "该任务含网页自动化步骤，请在蛋蛋助手界面内执行")
            if any(s.type.startswith("screen_") and s.enabled for s in task.steps):
                raise HTTPException(409, "该任务含屏幕识别步骤，需读取当前桌面画面，"
                                        "请在蛋蛋助手界面内执行，并先在设置中授权屏幕识别")
            if any(s.type.startswith("input_") and s.enabled for s in task.steps):
                raise HTTPException(409, "该任务含系统级键鼠控制步骤，请在蛋蛋助手界面内"
                                        "执行，并先在设置中开启键鼠控制")
            if any(s.type == "user_interaction" and s.enabled for s in task.steps):
                raise HTTPException(409, "该任务含需要你手动参与的暂停等待步骤"
                                        "（验证码/人机验证等），请在蛋蛋助手界面内执行")
            # 凭据引用（${站点:username/secret}）必须经界面弹窗、由用户本人填写
            cred_sites = scan_credential_refs(task)
            if cred_sites:
                sites = "、".join(f"「{s}」" for s, _ in cred_sites)
                raise HTTPException(
                    409, f"该任务需要 {sites} 的登录用户名/口令，个人信息必须由你"
                         "本人填写：请在蛋蛋助手界面内执行，任务开始前会弹窗一次"
                         "性收集，可选择仅本次内存使用或加密保存到凭据库。")

            sched = self._ensure_scheduler()
            # 同一任务不允许并发重复执行：上一次还在排队/运行中就拒绝。
            # 否则两个引擎实例同时消费同一份任务（断点、取消、日志互相踩踏）。
            for jid, tid in self._job_task.items():
                if tid != task_id:
                    continue
                rec = self._find_record(jid)
                if rec is not None and rec.state in (JobState.PENDING,
                                                     JobState.RUNNING):
                    raise HTTPException(
                        409, f"该任务已在执行中（job_id: {jid}），"
                             "请等待其完成后再重新提交")
            # 顺手清理已被调度器驱逐的作业映射（_jobs 有终态记录上限），
            # 防止 _job_task 随长期运行无限增长
            for stale in [j for j in self._job_task
                          if self._find_record(j) is None]:
                self._job_task.pop(stale, None)
            self._prune_old_schedulers()
            job_id_holder: list[str | None] = [None]

            def runner(ctx: JobContext) -> None:
                engine = TaskEngine(role=self.settings.role)
                outcome: dict = {"ok": None, "summary": ""}
                last_error: dict = {"msg": ""}
                log_lock = threading.Lock()

                def _emit_log(level: str, msg: str) -> None:
                    # 记住首个 error 级日志，作为最终失败原因（含步骤具体报错）
                    if level == "error" and not last_error["msg"]:
                        last_error["msg"] = msg.strip()
                    with log_lock:
                        jid = job_id_holder[0]
                        rec = sched.get(jid) if jid else None
                        if rec is not None:
                            rec.logs.append(f"[{level}] {msg}")

                def _on_step(index: int, state: str) -> None:
                    if state == "error":
                        # 调度器以 failed_step+1 作为下次起始步骤：记账为该步的前一步，
                        # 使重试「从失败步骤继续」而非跳过失败步骤。
                        ctx.failed_step = index - 1

                def _on_finished(ok: bool, summary: str) -> None:
                    outcome["ok"] = ok
                    outcome["summary"] = summary

                engine.log_message.connect(_emit_log)
                engine.step_state.connect(_on_step)
                engine.progress.connect(lambda _cur, _total: None)
                engine.task_finished.connect(_on_finished)

                # 协作式取消：后台轮询取消标记，一旦置位便请求引擎停止
                watcher_stop = threading.Event()

                def _watch() -> None:
                    while not watcher_stop.wait(0.2):
                        if ctx.is_cancelled():
                            engine.request_stop()

                watcher = threading.Thread(target=_watch, daemon=True)
                watcher.start()
                try:
                    engine.run_task(task, start_step=ctx.start_step)
                finally:
                    watcher_stop.set()
                    watcher.join(timeout=2.0)

                if ctx.is_cancelled():
                    raise RuntimeError("已取消")
                if not outcome["ok"]:
                    raise RuntimeError(
                        last_error["msg"] or outcome["summary"] or "任务执行失败")

            job_id = sched.submit(
                name=task.name, runner=runner, max_retries=3,
                backoff_base=self._backoff_base, agent_id="api", on_log=None)
            job_id_holder[0] = job_id
            self._job_task[job_id] = task_id
            return {"job_id": job_id, "state": "pending", "attempts": 0}

        @router.get("/jobs/{job_id}", tags=["执行"],
                    dependencies=[Depends(self._auth)], summary="查询执行结果")
        def job_status(job_id: str) -> dict:
            rec = self._find_record(job_id)
            if rec is None:
                raise HTTPException(404, "作业不存在")
            if rec.state.value == "done":
                summary = "任务完成"
            elif rec.state.value == "failed":
                summary = rec.error
            else:
                summary = ""
            return {"job_id": rec.id,
                    "task_id": self._job_task.get(job_id, ""),
                    "state": rec.state.value, "success": rec.ok,
                    "summary": summary, "attempts": rec.attempts,
                    "agent_id": rec.agent_id,
                    "logs": list(rec.logs[-200:]), "start_step": rec.start_step}

        # 支付宝开放平台只读桥接（状态/授权/余额/账单/建议/清除）
        # 惰性创建：兼容绕过 __init__ 构造的测试/嵌入式用法
        if not hasattr(self, "_alipay"):
            self._alipay = AlipayBridge(self.settings)
        self._alipay.register(router, self._auth)

    # ------------------------------------------------------------------
    def _ensure_scheduler(self) -> TaskScheduler:
        if self._scheduler is None:
            self._scheduler = TaskScheduler(max_workers=4, gui_slots=1, max_queue=256)
        return self._scheduler

    def _find_record(self, job_id: str):
        """按 job_id 查任务记录：先查当前调度器，再查退养的旧调度器。"""
        sched = self._scheduler
        if sched is not None:
            rec = sched.get(job_id)
            if rec is not None:
                return rec
        for old in self._old_schedulers:
            rec = old.get(job_id)
            if rec is not None:
                return rec
        return None

    def _prune_old_schedulers(self) -> None:
        """清掉已无未完成（pending/running）任务的退养调度器。"""
        kept: list[TaskScheduler] = []
        for old in self._old_schedulers:
            st = old.stats()
            if st["pending"] or st["running"]:
                kept.append(old)
        self._old_schedulers = kept

    def start(self) -> str:
        if self._thread and self._thread.is_alive():
            return self.base_url()
        self._ensure_scheduler()
        host, port, tls = (self.settings.api_host, self.settings.api_port,
                           self.settings.api_tls)
        cfg_kwargs: dict = {"host": host, "port": port, "log_level": "warning"}
        if tls:
            # uvicorn 0.50+ 通过 ssl_context_factory 注入自定义上下文；
            # 同时提供证书路径以便其判定 SSL 开启
            from dandanzhushou.security.certs import CERT_FILE, KEY_FILE_PEM
            cfg_kwargs["ssl_certfile"] = str(CERT_FILE)
            cfg_kwargs["ssl_keyfile"] = str(KEY_FILE_PEM)
            cfg_kwargs["ssl_context_factory"] = lambda config, default_factory: \
                build_tls13_ssl_context()
        config = uvicorn.Config(self.app, **cfg_kwargs)
        self._server = uvicorn.Server(config)
        self._bound_url = self._make_url(host, port, tls)
        self._thread = threading.Thread(
            target=self._server.run, name="蛋蛋助手-API", daemon=True)
        self._thread.start()
        audit.record("API_START", category="tls" if tls else "plain",
                     extra={"success": True})
        return self._bound_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        self._bound_url = ""
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            # 退养而非丢弃：执行中的任务在守护线程里继续跑，必须保持可查
            # （否则用户提交后立刻改设置重启服务，作业状态就永远 404）
            self._old_schedulers.append(self._scheduler)
            self._scheduler = None
            self._prune_old_schedulers()

    def base_url(self) -> str:
        """当前真正可访问的服务地址。

        服务运行中返回它实际绑定的地址（不随设置改动而变）；未运行时按当前
        设置推算——即下一次 start() 将会绑定的地址。
        """
        if self._thread is not None and self._thread.is_alive() and self._bound_url:
            return self._bound_url
        return self._make_url(self.settings.api_host, self.settings.api_port,
                              self.settings.api_tls)

    @staticmethod
    def _make_url(host: str, port: int, tls: bool) -> str:
        scheme = "https" if tls else "http"
        return f"{scheme}://{host}:{port}{API_PREFIX}"