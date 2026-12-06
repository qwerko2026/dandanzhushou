# -*- coding: utf-8 -*-
"""资源池单元测试：桌面互斥、CPU 容量、原子获取与幂等释放。"""
import threading
import time

import pytest

from dandanzhushou.core.resources import Resource, ResourcePool


def test_desktop_is_exclusive():
    pool = ResourcePool(cpu_slots=4, desktop_slots=1)
    first = pool.try_acquire("a", {Resource.DESKTOP})
    assert first is not None
    assert pool.try_acquire("b", {Resource.DESKTOP}) is None
    pool.release(first)
    assert pool.try_acquire("b", {Resource.DESKTOP}) is not None


def test_cpu_capacity_and_independence():
    pool = ResourcePool(cpu_slots=2, desktop_slots=1)
    assert pool.try_acquire("a", {Resource.CPU}) is not None
    assert pool.try_acquire("b", {Resource.CPU}) is not None
    assert pool.try_acquire("c", {Resource.CPU}) is None
    # 桌面资源与 CPU 独立：CPU 占满不影响桌面任务
    assert pool.try_acquire("desk", {Resource.DESKTOP}) is not None


def test_multi_resource_acquire_is_atomic():
    pool = ResourcePool(cpu_slots=2, desktop_slots=1)
    desk = pool.try_acquire("desk", {Resource.DESKTOP})
    assert desk is not None
    # 桌面不足时，不能只占用 CPU 的一半资源
    assert pool.try_acquire("both", {Resource.CPU, Resource.DESKTOP}) is None
    assert pool.active(Resource.CPU) == 0
    pool.release(desk)
    both = pool.try_acquire("both", {Resource.CPU, Resource.DESKTOP})
    assert both is not None
    assert pool.active(Resource.CPU) == 1
    assert pool.active(Resource.DESKTOP) == 1


def test_release_is_idempotent():
    pool = ResourcePool(cpu_slots=1)
    lease = pool.try_acquire("a", {Resource.CPU})
    assert lease is not None
    pool.release(lease)
    pool.release(lease)          # 重复释放不得把计数减成负数
    assert pool.active(Resource.CPU) == 0
    assert pool.try_acquire("b", {Resource.CPU}) is not None


def test_release_none_and_invalid_requests():
    pool = ResourcePool()
    pool.release(None)
    with pytest.raises(ValueError):
        pool.try_acquire("a", set())
    with pytest.raises(ValueError):
        pool.try_acquire("a", {"gpu"})


def test_snapshot_reflects_usage():
    pool = ResourcePool(cpu_slots=2, desktop_slots=1)
    lease = pool.try_acquire("a", {Resource.CPU})
    snap = pool.snapshot()
    assert snap["cpu"] == {"active": 1, "capacity": 2}
    assert snap["desktop"] == {"active": 0, "capacity": 1}
    pool.release(lease)
    assert pool.snapshot()["cpu"]["active"] == 0


def test_concurrent_acquire_never_overlaps_desktop():
    """并发抢桌面租约时，同一时刻最多只有一个持有者。"""
    pool = ResourcePool(cpu_slots=4, desktop_slots=1)
    active = 0
    peak = 0
    lock = threading.Lock()

    def grab():
        nonlocal active, peak
        lease = pool.try_acquire("j", {Resource.DESKTOP})
        if lease is None:
            return
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.01)
        with lock:
            active -= 1
        pool.release(lease)

    threads = [threading.Thread(target=grab) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak == 1
    assert pool.active(Resource.DESKTOP) == 0
