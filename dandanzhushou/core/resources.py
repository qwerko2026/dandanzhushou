# -*- coding: utf-8 -*-
"""执行资源模型：计算槽位与桌面独占租约。

P0 只定义两类资源：

- ``CPU``：文件、应用、数据等计算类任务，可多路并行；
- ``DESKTOP``：键鼠、屏幕识别、浏览器内核、人工交互的合并资源。
  一台电脑只有一套键鼠和一块屏幕，这类任务必须串行。

资源获取是**原子**的：申请多个资源时要么全部拿到，要么一个都不占，
避免「先占 CPU 再等桌面」这类部分持有导致的死锁。租约由调度器在执行
线程的 ``finally`` 中释放；重复释放是安全的。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from enum import Enum


class Resource(str, Enum):
    """可被任务独占的资源类别。"""

    CPU = "cpu"
    DESKTOP = "desktop"


@dataclass(frozen=True)
class Lease:
    """一次成功获取的资源租约（不可变，重复释放由池按 token 去重）。"""

    job_id: str
    resources: frozenset[Resource]
    acquired_at: float = field(default_factory=time.time)
    token: int = 0                       # 池内部编号，用于幂等释放

    def describe(self) -> str:
        return ",".join(sorted(r.value for r in self.resources))


class ResourcePool:
    """线程安全的资源池。

    所有资源共用一把锁，申请时先整体检查再统一占用：不会出现多个资源
    分别加锁造成的死锁，也不会让任务只拿到一半资源。
    """

    def __init__(self, cpu_slots: int = 4, desktop_slots: int = 1) -> None:
        self._capacity = {
            Resource.CPU: max(1, int(cpu_slots)),
            Resource.DESKTOP: max(1, int(desktop_slots)),
        }
        self._active = {r: 0 for r in self._capacity}
        self._leases: dict[int, Lease] = {}
        self._next_token = 0
        self._lock = threading.Lock()

    def try_acquire(self, job_id: str,
                    resources) -> Lease | None:
        """尝试原子获取一组资源；任一资源不足时返回 None 且不占用任何资源。"""
        requested = frozenset(resources)
        if not requested:
            raise ValueError("资源集合不能为空")
        with self._lock:
            for r in requested:
                if r not in self._capacity:
                    raise ValueError(f"未知资源类型：{r}")
                if self._active[r] >= self._capacity[r]:
                    return None
            for r in requested:
                self._active[r] += 1
            self._next_token += 1
            lease = Lease(job_id=str(job_id), resources=requested,
                          token=self._next_token)
            self._leases[lease.token] = lease
            return lease

    def release(self, lease: Lease | None) -> None:
        """释放租约；None 或重复释放都不产生副作用。"""
        if lease is None:
            return
        with self._lock:
            if self._leases.pop(lease.token, None) is None:
                return
            for r in lease.resources:
                if self._active[r] > 0:
                    self._active[r] -= 1

    def active(self, resource: Resource) -> int:
        with self._lock:
            return self._active.get(resource, 0)

    def snapshot(self) -> dict[str, dict[str, int]]:
        """当前占用快照（供监控/排查，不参与调度判定）。"""
        with self._lock:
            return {
                r.value: {"active": self._active[r],
                          "capacity": self._capacity[r]}
                for r in self._capacity
            }
