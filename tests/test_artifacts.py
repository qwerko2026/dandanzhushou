# -*- coding: utf-8 -*-
"""产物仓库单元测试：存取、键名列表、上限与清理。"""
import pytest

from dandanzhushou.core.artifacts import ArtifactStore


def test_put_and_get():
    store = ArtifactStore()
    assert store.put("p1", "n1", "k1", "hello") is True
    assert store.get("p1", "n1", "k1") == "hello"
    assert store.get("p1", "n1", "nx") is None
    assert store.get("px", "n1", "k1") is None


def test_list_keys():
    store = ArtifactStore()
    store.put("p1", "a", "x", 1)
    store.put("p1", "a", "y", 2)
    store.put("p1", "b", "z", 3)
    store.put("p2", "a", "w", 4)
    assert store.list_keys("p1") == ["x", "y", "z"]
    assert store.list_keys("p1", "a") == ["x", "y"]
    assert store.list_keys("p1", "b") == ["z"]
    assert store.list_keys("p2", "a") == ["w"]


def test_invalid_key_rejected():
    store = ArtifactStore()
    assert store.put("", "n", "k", "v") is False
    assert store.put("p", "", "k", "v") is False
    assert store.put("p", "n", "", "v") is False


def test_oversize_rejected():
    store = ArtifactStore()
    assert store.put("p", "n", "k", "x" * (1_048_576 + 1)) is False
    assert store.get("p", "n", "k") is None


def test_clear_plan():
    store = ArtifactStore()
    store.put("p1", "a", "x", 1)
    store.put("p1", "b", "y", 2)
    store.put("p2", "c", "z", 3)
    assert store.clear_plan("p1") == 2
    assert store.get("p1", "a", "x") is None
    assert store.get("p2", "c", "z") == 3
