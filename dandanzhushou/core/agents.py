# -*- coding: utf-8 -*-
"""Agent 注册表：执行身份、权重与并发额度。

P1 只做调度所需的元数据，不创建线程、不加载模型：Agent 是任务的提交
身份，并发上限仍由 ``ResourcePool`` 的租约做最终约束。注册表提供的是
**公平份额**——防止某个 Agent 一次提交大量任务占满全部槽位。

额度语义
--------
- 只在「活跃 Agent」（有 pending/running 任务）之间按权重分配容量；
  没有任务的身份不会稀释别人的份额；
- ``weight`` 越大分到的并发越多，计算结果至少为 1；
- ``max_inflight`` 大于 0 时作为额外硬上限；
- 未知 ``agent_id`` 首次出现时按默认权重自动注册，避免调用方必须先
  注册才能提交任务。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field


@dataclass(frozen=True)
class AgentSpec:
    """一个执行身份的调度元数据。"""

    id: str
    name: str = ""
    weight: int = 1              # 公平份额权重（>=1）
    max_inflight: int = 0        # 额外在飞上限；0 = 不额外限制

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("Agent id 不能为空")
        if self.weight < 1:
            raise ValueError("Agent weight 必须 >= 1")
        if self.max_inflight < 0:
            raise ValueError("Agent max_inflight 不能为负数")


class AgentRegistry:
    """线程安全的 Agent 注册表。"""

    def __init__(self, specs: list[AgentSpec] | None = None) -> None:
        self._lock = threading.RLock()
        self._specs: dict[str, AgentSpec] = {
            # 兼容 P0 及此前所有未指定身份的调用方
            "default": AgentSpec(id="default", name="默认执行身份"),
        }
        for spec in specs or []:
            self.register(spec)

    def register(self, spec: AgentSpec) -> AgentSpec:
        with self._lock:
            self._specs[spec.id] = spec
            return spec

    def get(self, agent_id: str) -> AgentSpec:
        with self._lock:
            return self._ensure_unlocked(agent_id)

    def all(self) -> list[AgentSpec]:
        with self._lock:
            return list(self._specs.values())

    def quota(self, agent_id: str, capacity: int,
              active_agent_ids=None) -> int:
        """计算该 Agent 当前可用的最大在飞数（至少 1）。

        :param capacity: 全局并发容量（本项目取 CPU 槽位数）
        :param active_agent_ids: 参与本轮分配的 Agent；None 表示全部已注册
        """
        capacity = max(1, int(capacity))
        with self._lock:
            spec = self._ensure_unlocked(agent_id)
            if active_agent_ids is None:
                ids = set(self._specs)
            else:
                ids = set(active_agent_ids)
            ids.add(agent_id)
            total_weight = sum(self._ensure_unlocked(a).weight for a in ids)
            share = max(1, int(spec.weight * capacity / max(1, total_weight)))
            if spec.max_inflight > 0:
                share = min(share, spec.max_inflight)
            return max(1, share)

    def _ensure_unlocked(self, agent_id: str) -> AgentSpec:
        """取规格；未知身份按默认权重注册（调用方须持锁）。"""
        key = str(agent_id or "").strip()
        if not key:
            key = "default"
        spec = self._specs.get(key)
        if spec is None:
            spec = AgentSpec(id=key, name=key)
            self._specs[key] = spec
        return spec
