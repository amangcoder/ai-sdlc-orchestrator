"""Integration tests for the engineering-plan fan-out phase.

Verifies:
- Per-requirement granularity in standard mode (4 reqs → 4 agents)
- Per-AC granularity in thorough mode (4 reqs × 3 ACs → 12 agents)
- Correct ``eng-plan/*`` namespace keys (no collisions)
- Seed-before-dispatch ordering (seed/engineering_plan entries exist before dispatch)
- Schema-valid merged engineering_plan artifact

All tests use mocked ``invoke_agent`` and claude-flow memory calls — no live LLM
invocations.  Covers AC-018 invariants for the engineering-plan phase.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import FanOutAgentSpec, FanOutCoordinator
from orchestrator.fanout.engineering_plan import (
    _build_per_ac_agents,
    _build_per_requirement_agents,
    run_engineering_plan_fanout,
)
from orchestrator.fanout.merge import (
    merge_engineering_plan_artifacts,
    validate_merged_artifact,
)
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_config(
    speed_mode: SpeedMode = SpeedMode.STANDARD,
    max_concurrent: int = 5,
) -> MagicMock:
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = max_concurrent
    config.knowledge_context = None
    config.knowledge = None
    config.workspace_root = "/tmp/test"
    config.claude_flow = MagicMock()
    config.claude_flow.enabled = False
    return config


def _make_prd(
    num_reqs: int = 4,
    acs_per_req: int = 3,
) -> dict[str, Any]:
    """Build a PRD dict with the specified number of requirements and ACs."""
    requirements: list[dict[str, Any]] = []
    for i in range(1, num_reqs + 1):
        req_id = f"REQ-{i:03d}"
        acs = [
            {"id": f"AC-{i:03d}-{j}", "criteria": f"Acceptance criterion {j} for {req_id}"}
            for j in range(1, acs_per_req + 1)
        ]
        requirements.append({
            "id": req_id,
            "description": f"Requirement {i} implementation details",
            "priority": "must-have",
            "acceptance_criteria": acs,
        })

    return {
        "title": "Test Feature PRD",
        "overview": "A test PRD for integration testing.",
        "goals": ["Goal 1"],
        "requirements": requirements,
    }


def _make_eng_plan_sub_artifact(source: str) -> dict[str, Any]:
    """Build a valid engineering-plan sub-artifact for merge testing."""
    return {
        "strategy": f"Implementation strategy from {source} — a thorough approach for this requirement.",
        "implementation_order": [
            {
                "phase": f"Phase-{source}",
                "description": f"Implementation phase for {source}",
                "tasks": [f"Task for {source}"],
                "dependencies": [],
            }
        ],
        "risk_areas": [
            {"area": f"Risk area for {source}", "risk": f"Risk from {source}", "mitigation": f"Mitigate {source}"}
        ],
        "testing_strategy": f"Testing strategy for {source} — comprehensive test coverage plan.",
        "_source_specialist": source,
    }


# ── Per-requirement granularity (standard mode) ─────────────────────────────


class TestPerRequirementGranularity:
    """Standard mode spawns one agent per requirement."""

    def test_4_requirements_produce_4_agents(self) -> None:
        """4 requirements → 4 agent specs."""
        prd = _make_prd(num_reqs=4)
        agents = _build_per_requirement_agents(prd, "feature")
        assert len(agents) == 4

    def test_1_requirement_produces_1_agent(self) -> None:
        """1 requirement → 1 agent spec."""
        prd = _make_prd(num_reqs=1)
        agents = _build_per_requirement_agents(prd, "feature")
        assert len(agents) == 1

    def test_agent_ids_contain_req_id(self) -> None:
        """Each agent_id should reference its requirement ID."""
        prd = _make_prd(num_reqs=3)
        agents = _build_per_requirement_agents(prd, "feature")
        for agent in agents:
            assert "eng-plan-REQ-" in agent.agent_id

    def test_all_agents_use_eng_planner_role(self) -> None:
        """All agents should use PER_REQUIREMENT_ENG_PLANNER role."""
        prd = _make_prd(num_reqs=2)
        agents = _build_per_requirement_agents(prd, "feature")
        for agent in agents:
            assert agent.role == AgentRole.PER_REQUIREMENT_ENG_PLANNER.value

    def test_no_inter_agent_dependencies(self) -> None:
        """Per-requirement agents have no inter-dependencies."""
        prd = _make_prd(num_reqs=4)
        agents = _build_per_requirement_agents(prd, "feature")
        for agent in agents:
            assert agent.depends_on == []

    def test_empty_requirements_returns_empty(self) -> None:
        """A PRD with no requirements returns an empty agent list."""
        prd = {"requirements": []}
        agents = _build_per_requirement_agents(prd, "feature")
        assert agents == []


# ── Per-AC granularity (thorough mode) ───────────────────────────────────────


class TestPerACGranularity:
    """Thorough/paranoid mode spawns one agent per acceptance criterion."""

    def test_4_reqs_3_acs_produce_12_agents(self) -> None:
        """4 requirements × 3 ACs each → 12 agents."""
        prd = _make_prd(num_reqs=4, acs_per_req=3)
        agents = _build_per_ac_agents(prd, "feature")
        assert len(agents) == 12

    def test_2_reqs_2_acs_produce_4_agents(self) -> None:
        """2 requirements × 2 ACs each → 4 agents."""
        prd = _make_prd(num_reqs=2, acs_per_req=2)
        agents = _build_per_ac_agents(prd, "feature")
        assert len(agents) == 4

    def test_agent_ids_contain_ac_id(self) -> None:
        """Each agent_id should reference its AC ID."""
        prd = _make_prd(num_reqs=2, acs_per_req=2)
        agents = _build_per_ac_agents(prd, "feature")
        for agent in agents:
            assert "-ac-" in agent.agent_id

    def test_namespace_keys_are_unique(self) -> None:
        """All per-AC agents must have unique namespace keys."""
        prd = _make_prd(num_reqs=4, acs_per_req=3)
        agents = _build_per_ac_agents(prd, "feature")
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys)), f"Duplicate keys: {keys}"

    def test_all_agents_use_eng_planner_role(self) -> None:
        """Per-AC agents also use the PER_REQUIREMENT_ENG_PLANNER role."""
        prd = _make_prd(num_reqs=2, acs_per_req=2)
        agents = _build_per_ac_agents(prd, "feature")
        for agent in agents:
            assert agent.role == AgentRole.PER_REQUIREMENT_ENG_PLANNER.value


# ── Namespace key tests ──────────────────────────────────────────────────────


class TestEngPlanNamespaceKeys:
    """Verify eng-plan/* namespace keys and uniqueness."""

    def test_per_requirement_keys_use_eng_plan_prefix(self) -> None:
        """Per-requirement namespace keys must start with 'eng-plan/'."""
        prd = _make_prd(num_reqs=3)
        agents = _build_per_requirement_agents(prd, "feature")
        for agent in agents:
            assert agent.namespace_key.startswith("eng-plan/"), (
                f"Expected 'eng-plan/' prefix, got '{agent.namespace_key}'"
            )

    def test_per_ac_keys_use_eng_plan_prefix(self) -> None:
        """Per-AC namespace keys must also start with 'eng-plan/'."""
        prd = _make_prd(num_reqs=2, acs_per_req=2)
        agents = _build_per_ac_agents(prd, "feature")
        for agent in agents:
            assert agent.namespace_key.startswith("eng-plan/"), (
                f"Expected 'eng-plan/' prefix, got '{agent.namespace_key}'"
            )

    def test_no_namespace_collisions_per_requirement(self) -> None:
        """Per-requirement agents have unique namespace keys."""
        prd = _make_prd(num_reqs=6)
        agents = _build_per_requirement_agents(prd, "feature")
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys))

    def test_no_namespace_collisions_per_ac(self) -> None:
        """Per-AC agents have unique namespace keys."""
        prd = _make_prd(num_reqs=4, acs_per_req=3)
        agents = _build_per_ac_agents(prd, "feature")
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys))

    def test_per_requirement_key_contains_req_id(self) -> None:
        """Per-requirement namespace key should include 'req-<id>'."""
        prd = _make_prd(num_reqs=2)
        agents = _build_per_requirement_agents(prd, "feature")
        for agent in agents:
            assert "/req-" in agent.namespace_key


# ── Seed-before-dispatch ordering ────────────────────────────────────────────


class TestEngPlanSeedBeforeDispatch:
    """Verify seed/engineering_plan entries are written before dispatch."""

    @pytest.mark.asyncio
    async def test_seed_called_before_dispatch_standard(self) -> None:
        """Standard mode: seed → dispatch ordering."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)
        call_order: list[str] = []

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord

            async def _track_seed(*a: Any, **kw: Any) -> None:
                call_order.append("seed_memory")

            async def _track_dispatch(*a: Any, **kw: Any) -> None:
                call_order.append("dispatch")
                return None

            mock_coord.seed_memory.side_effect = _track_seed
            mock_coord.dispatch.side_effect = _track_dispatch

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=2),
                speed_mode=SpeedMode.STANDARD,
            )

            assert call_order == ["seed_memory", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_called_before_dispatch_thorough(self) -> None:
        """Thorough mode: seed → dispatch ordering."""
        config = _make_config(speed_mode=SpeedMode.THOROUGH)
        call_order: list[str] = []

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord

            async def _track_seed(*a: Any, **kw: Any) -> None:
                call_order.append("seed_memory")

            async def _track_dispatch(*a: Any, **kw: Any) -> None:
                call_order.append("dispatch")
                return None

            mock_coord.seed_memory.side_effect = _track_seed
            mock_coord.dispatch.side_effect = _track_dispatch

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=2, acs_per_req=3),
                speed_mode=SpeedMode.THOROUGH,
            )

            assert call_order == ["seed_memory", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_contains_feature_request_and_prd(self) -> None:
        """Seed must include feature_request and prd."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build feature",
                prd=_make_prd(num_reqs=2),
                speed_mode=SpeedMode.STANDARD,
            )

            mock_coord.seed_memory.assert_awaited_once()
            seed_call = mock_coord.seed_memory.call_args
            upstream = seed_call.args[0] if seed_call.args else seed_call.kwargs.get("upstream_data", {})
            assert "feature_request" in upstream
            assert "prd" in upstream

    @pytest.mark.asyncio
    async def test_seed_prefix_is_seed_engineering_plan(self) -> None:
        """The namespace manager generates seed/engineering_plan prefix."""
        from orchestrator.fanout.memory_namespace import MemoryNamespaceManager

        mgr = MemoryNamespaceManager(phase="engineering_plan")
        assert mgr.seed_prefix() == "seed/engineering_plan"


# ── Schema-valid merged artifact ─────────────────────────────────────────────


class TestMergedEngPlanValidation:
    """Verify merged engineering-plan artifact passes Pydantic validation."""

    def test_merged_artifact_validates(self) -> None:
        """Merging valid sub-artifacts should produce a schema-valid engineering_plan."""
        sub_artifacts = [
            _make_eng_plan_sub_artifact(f"eng-plan-REQ-{i:03d}")
            for i in range(1, 5)
        ]

        merged = merge_engineering_plan_artifacts(sub_artifacts)
        validate_merged_artifact(merged, "engineering_plan")

        assert "strategy" in merged
        assert "implementation_order" in merged
        assert "merge_metadata" in merged

    def test_merged_artifact_concatenates_strategies(self) -> None:
        """Strategies from all sub-artifacts should be concatenated."""
        sub_artifacts = [
            _make_eng_plan_sub_artifact("source-1"),
            _make_eng_plan_sub_artifact("source-2"),
        ]

        merged = merge_engineering_plan_artifacts(sub_artifacts)
        assert "source-1" in merged["strategy"]
        assert "source-2" in merged["strategy"]

    def test_merge_metadata_tracks_sources(self) -> None:
        """merge_metadata.source_specialists should include all sub-artifact sources."""
        sub_artifacts = [
            _make_eng_plan_sub_artifact("planner-A"),
            _make_eng_plan_sub_artifact("planner-B"),
        ]

        merged = merge_engineering_plan_artifacts(sub_artifacts)
        specialists = merged["merge_metadata"]["source_specialists"]
        assert "planner-A" in specialists
        assert "planner-B" in specialists


# ── End-to-end fan-out ───────────────────────────────────────────────────────


class TestEndToEndEngPlanFanout:
    """End-to-end engineering-plan fan-out with mocked coordinator."""

    @pytest.mark.asyncio
    async def test_turbo_returns_none(self) -> None:
        """Turbo mode skips fan-out entirely."""
        config = _make_config()
        result = await run_engineering_plan_fanout(
            config=config,
            workspace=Path("/tmp/test"),
            feature_request="feature",
            prd=_make_prd(num_reqs=2),
            speed_mode=SpeedMode.TURBO,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_standard_mode_dispatches_per_requirement(self) -> None:
        """Standard mode: 4 requirements → 4 agents dispatched."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=4),
                speed_mode=SpeedMode.STANDARD,
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 4

    @pytest.mark.asyncio
    async def test_thorough_mode_dispatches_per_ac(self) -> None:
        """Thorough mode: 4 reqs × 3 ACs → 12 agents dispatched."""
        config = _make_config(speed_mode=SpeedMode.THOROUGH)

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=4, acs_per_req=3),
                speed_mode=SpeedMode.THOROUGH,
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 12

    @pytest.mark.asyncio
    async def test_paranoid_mode_uses_per_ac_granularity(self) -> None:
        """Paranoid mode should also use per-AC granularity like thorough."""
        config = _make_config(speed_mode=SpeedMode.PARANOID)

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=3, acs_per_req=2),
                speed_mode=SpeedMode.PARANOID,
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 6  # 3 reqs × 2 ACs
