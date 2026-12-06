# -*- coding: utf-8 -*-
"""观察-重规划闭环（agent loop）。

视觉步骤在当前屏幕上找不到目标时，执行引擎不直接判任务失败，而是把
「已完成步骤 + 失败动作 + 错误 + 当前屏幕元素图」交给规划器重新规划
剩余动作，同一任务最多重规划 ``MAX_REPLANS`` 次；规划器也无力回天时
优雅停止并把当前屏幕元素清单回显给用户。

网页步骤执行失败（打不开/被拦截）走同一闭环的第二条通道（``stage=web``）：
不带屏幕元素图，只把失败原因交给规划器，由它自行决定换用什么做法
（含联网搜索镜像/替代入口）。

分层约定：本模块属于 core 层，只定义闭环协议与数据结构，**不依赖任何
具体 AI 实现**。规划回调由装配层（UI 启动时注入 AIEngine.replan，
测试时注入内存假规划器），因此核心自动化能力不绑定某个模型后端。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Protocol

from dandanzhushou.core import Step
from dandanzhushou.core.automation import screen_model

#: 同一任务内最多重规划次数（防止异常界面下无限换招）
MAX_REPLANS = 2

#: 带给规划器 / 回显给用户的元素清单条数上限
ELEMENT_LIMIT = 60


class ElementNotFoundError(RuntimeError):
    """视觉步骤在屏幕上找不到可操作目标——可交给规划器重试的失败。

    与授权缺失、用户主动取消等失败不同：这类失败意味着「计划与当前
    界面不符」，正是重规划闭环的触发条件。
    """

    def __init__(self, message: str, target: str = "",
                 reason: str = "not_found") -> None:
        super().__init__(message)
        #: 没能找到的目标文字/类型
        self.target = target
        #: not_found（超时未见） / not_clickable（存在但禁用/不可交互）
        self.reason = reason


class WebAccessFailure(RuntimeError):
    """网页步骤执行失败（打不开/被拦截/页面与计划不符）——可交给规划器换做法。

    与 :class:`ElementNotFoundError` 并列的第二类可重规划失败：错误文本已含
    原因诊断。规划器可据此自行决定改用别的渠道（例如联网搜索可用的镜像或
    替代入口），**不在提示词里写死「遇到打不开就搜索镜像」之类场景规则**。
    """

    def __init__(self, message: str, url: str = "") -> None:
        super().__init__(message)
        #: 失败的目标网址（可能为空）
        self.url = url


@dataclass
class ReplanRequest:
    """交给规划器的一次重规划请求（全部为可序列化的普通数据）。"""

    #: 原任务名
    task_name: str
    #: 失败步骤想完成的动作（人话描述，也用于安全复检）
    goal: str
    #: 失败步骤 {"type","params","name"}
    failed_step: dict
    #: 运行时报错原文
    error: str
    #: 已成功完成的步骤（规划器不得重复）
    completed: list[dict] = field(default_factory=list)
    #: 原计划中尚未执行的步骤（失败步之后的部分）
    remaining: list[dict] = field(default_factory=list)
    #: 当前屏幕元素图文本（describe_model，仅文字与坐标，无图像）
    screen: str = ""
    #: 元素精简结构（与 screen 同源，便于程序化断言/审计）
    elements: list[dict] = field(default_factory=list)
    #: 前台窗口标题
    window_title: str = ""
    #: 第几次重规划（1-based）
    attempt: int = 1
    #: 失败类型：``screen``（视觉步骤找不到目标）或 ``web``（网页步骤失败）
    stage: str = "screen"
    #: 规划器等待模型加载/内存恢复期间轮询调用；返回 True 即立刻放弃等待
    #: （用户点了「停止」）。不进入提示词，纯运行时控制。
    cancel_check: Callable[[], bool] | None = None

    def prompt_payload(self) -> dict:
        """转成提示词构建器使用的纯字典（与本 dataclass 字段同名）。"""
        return {
            "task_name": self.task_name,
            "goal": self.goal,
            "failed_step": self.failed_step,
            "error": self.error,
            "completed": self.completed,
            "remaining": self.remaining,
            "screen": self.screen,
            "window_title": self.window_title,
            "attempt": self.attempt,
            "stage": self.stage,
        }


@dataclass
class ReplanReply:
    """规划器给出的替代计划：替换原任务的全部剩余步骤。"""

    steps: list[Step]
    note: str = ""


class Replanner(Protocol):
    """规划回调协议：返回 None 表示规划器当前不可用或放弃重规划。"""

    def __call__(self, request: ReplanRequest) -> ReplanReply | None: ...


def summarize_elements(model: screen_model.ScreenModel,
                       limit: int = ELEMENT_LIMIT) -> tuple[str, list[dict]]:
    """把当前屏幕元素图渲染成 ``(给大脑的文本, 精简元素列表)``。

    - 文本直接复用 :func:`screen_model.describe_model`（含定位规则教学）；
    - 精简列表只保留规划所需的非敏感字段，供程序化处理与条数审计。
    """
    text = screen_model.describe_model(model, max_elements=limit)
    items = [{
        "id": e.id, "type": e.type, "name": e.name[:40],
        "cx": e.cx, "cy": e.cy,
        "clickable": e.clickable, "enabled": e.enabled,
    } for e in model.elements[:limit]]
    return text, items
