# -*- coding: utf-8 -*-
"""Agent 注册表单元测试：默认身份、自动注册与公平份额计算。"""
import pytest

from dandanzhushou.core.agents import AgentRegistry, AgentSpec


class TestRegistration:
    def test_default_identity_exists(self):
        reg = AgentRegistry()
        spec = reg.get("default")
        assert spec.id == "default"
        assert spec.weight == 1
        assert spec.max_inflight == 0

    def test_unknown_agent_auto_registered(self):
        reg = AgentRegistry()
        spec = reg.get("desktop-agent")
        assert spec.id == "desktop-agent"
        assert spec.weight == 1
        # 自动注册后可在 all() 中查到
        assert any(s.id == "desktop-agent" for s in reg.all())

    def test_blank_agent_falls_back_to_default(self):
        reg = AgentRegistry()
        assert reg.get("").id == "default"
        assert reg.get("   ").id == "default"

    def test_invalid_spec_rejected(self):
        with pytest.raises(ValueError):
            AgentSpec(id="")
        with pytest.raises(ValueError):
            AgentSpec(id="a", weight=0)
        with pytest.raises(ValueError):
            AgentSpec(id="a", max_inflight=-1)


class TestQuota:
    """公平份额：只在活跃 Agent 之间按权重切分容量。"""

    def test_two_agents_split_evenly(self):
        reg = AgentRegistry([AgentSpec("a"), AgentSpec("b")])
        assert reg.quota("a", 4, {"a", "b"}) == 2
        assert reg.quota("b", 4, {"a", "b"}) == 2

    def test_three_agents_floor_at_least_one(self):
        reg = AgentRegistry([AgentSpec("a"), AgentSpec("b"), AgentSpec("c")])
        active = {"a", "b", "c"}
        assert reg.quota("a", 4, active) == 1
        assert reg.quota("b", 4, active) == 1
        assert reg.quota("c", 4, active) == 1

    def test_weight_controls_share(self):
        reg = AgentRegistry([AgentSpec("a", weight=3), AgentSpec("b")])
        assert reg.quota("a", 4, {"a", "b"}) == 3
        assert reg.quota("b", 4, {"a", "b"}) == 1

    def test_inactive_agents_do_not_dilute(self):
        """空闲身份不参与分母：否则长期不用的 default 会稀释活跃额度。"""
        reg = AgentRegistry([AgentSpec("a")])
        assert reg.quota("a", 4, {"a"}) == 4

    def test_max_inflight_caps_share(self):
        reg = AgentRegistry([AgentSpec("a", max_inflight=1)])
        assert reg.quota("a", 8, {"a"}) == 1

    def test_quota_never_below_one(self):
        reg = AgentRegistry([AgentSpec("a")])
        assert reg.quota("a", 1, {"a", "b", "c"}) >= 1
