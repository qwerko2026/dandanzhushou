# -*- coding: utf-8 -*-
"""产物存储：计划节点间传递数据的纯内存仓库。

- 按 ``(plan_id, node_key, artifact_key)`` 三级存取；
- 线程安全；
- 单条大小/每计划条目数/仓库总条目数均有上限（8GB 敏感）；
- 计划全部终态后自动清理，避免内存泄漏。
"""
from __future__ import annotations

import threading
from typing import Any

_MAX_SIZE = 1_048_576      # 单条值 1MB 上限
_MAX_PER_PLAN = 256        # 单个计划最多 256 条产物
_MAX_TOTAL = 2_048         # 全局最多 2048 条产物


class ArtifactStore:
    """线程安全的纯内存产物仓库。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[tuple[str, str, str], Any] = {}
        self._total = 0

    def put(self, plan_id: str, node: str, key: str, value: Any) -> bool:
        """写入产物。超限丢弃并返回 False。"""
        pid = str(plan_id or "").strip()
        n = str(node or "").strip()
        k = str(key or "").strip()
        if not (pid and n and k):
            return False
        with self._lock:
            plan_count = sum(1 for p, *_ in self._data if p == pid)
            if self._total >= _MAX_TOTAL and (pid, n, k) not in self._data:
                return False
            if plan_count >= _MAX_PER_PLAN and (pid, n, k) not in self._data:
                return False
            try:
                size = len(str(value))
            except Exception:  # noqa: BLE001
                return False
            if size > _MAX_SIZE:
                return False
            self._data[(pid, n, k)] = value
            self._total = len(self._data)
            return True

    def get(self, plan_id: str, node: str, key: str) -> Any | None:
        """读取指定节点、指定键的产物。"""
        with self._lock:
            return self._data.get((
                str(plan_id or "").strip(),
                str(node or "").strip(),
                str(key or "").strip(),
            ))

    def list_keys(self, plan_id: str, node: str | None = None) -> list[str]:
        """列出产物键名。"""
        pid = str(plan_id or "").strip()
        with self._lock:
            if node is None:
                return sorted({k for p, _, k in self._data if p == pid})
            n = str(node).strip()
            return sorted({k for p, nn, k in self._data
                           if p == pid and nn == n})

    def clear_plan(self, plan_id: str) -> int:
        """清理整计划产物，返回删除条数。"""
        pid = str(plan_id or "").strip()
        with self._lock:
            removed = [k for k in self._data if k[0] == pid]
            for k in removed:
                del self._data[k]
            self._total = len(self._data)
            return len(removed)
