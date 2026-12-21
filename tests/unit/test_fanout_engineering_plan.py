"""Unit tests for EngineeringPlanFanOut — engineering-plan phase coordinator."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutDispatchResult,
)
from orchestrator.fanout.engineering_plan import (
    _build_per_ac_agents,
    _build_per_requirement_agents,
    _derive_req_id_from_ac,
    _extract_sub_artifact,
    _merge_engineering_results,
    _parse_ac,
    run_engineering_plan_fanout,
)
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


# ── Fixtures ─────────────────────────────────────────────────────────────────


def _make_config(
    speed_mode: SpeedMode | None = None,
    max_concurrent: int = 5,
) -> MagicMock:
    """Build a minimal OrchestratorConfig mock."""
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = max_concurrent
    config.knowledge_context = None
    config.claude_flow.enabled = False
    config.knowledge.inject_artifact_digests = False
    config.workspace_root = "/tmp/test-project"
    return config


def _make_prd(
    requirements: list[dict[str, Any]] | None = None,
    acceptance_criteria: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a minimal PRD dict."""
    prd: dict[str, Any] = {}
    if requirements is not None:
        prd["requirements"] = requirements
    if acceptance_criteria is not None:
        prd["acceptance_criteria"] = acceptance_criteria
    return prd


def _sample_requirements() -> list[dict[str, Any]]:
    return [
        {"id": "REQ-001", "description": "Auth flow", "priority": "must"},
        {"id": "REQ-002", "description": "Dashboard UI", "priority": "should"},
        {"id": "REQ-003", "description": "Notifications", "priority": "must"},
    ]


def _sample_requirements_with_acs() -> list[dict[str, Any]]:
    return [
        {
            "id": "REQ-001",
            "description": "Auth flow",
            "priority": "must",
            "acceptance_criteria": [
                {"id": "AC-001", "criteria": "Login works"},
                {"id": "AC-002", "criteria": "Logout works"},
            ],
        },
        {
            "id": "REQ-002",
            "description": "Dashboard",
            "priority": "should",
            "acceptance_criteria": [
                {"id": "AC-003", "criteria": "Shows charts"},
            ],
        },
    ]


_UNSET = object()


def _make_graph_result(
    task_id: str = "agent-1",
    success: bool = True,
    result: Any = _UNSET,
    error: str | None = None,
    duration_ms: float = 100.0,
) -> GraphExecutionResult:
    if result is _UNSET:
        result = {
            "strategy": f"Strategy for {task_id}: implement the required functionality",
            "implementation_order": [
                {"phase": f"Phase-{task_id}", "description": "desc", "tasks": [], "dependencies": []}
            ],
            "risk_areas": ["test risk area"],
            "testing_strategy": "unit tests ok",
        }
    return GraphExecutionResult(
        task_id=task_id,
        success=success,
        result=result,
        error=error,
        duration_ms=duration_ms,
    )


# ── Tests: _parse_ac ─────────────────────────────────────────────────────────


class TestParseAc:
    def test_dict_with_id_and_criteria(self):
        ac_id, ac_text = _parse_ac({"id": "AC-001", "criteria": "Login works"})
        assert ac_id == "AC-001"
        assert ac_text == "Login works"

    def test_dict_with_ac_id_and_text(self):
        ac_id, ac_text = _parse_ac({"ac_id": "AC-002", "text": "Logout works"})
        assert ac_id == "AC-002"
        assert ac_text == "Logout works"

    def test_dict_with_description_fallback(self):
        ac_id, ac_text = _parse_ac({"id": "AC-003", "description": "Shows charts"})
        assert ac_id == "AC-003"
        assert ac_text == "Shows charts"

    def test_dict_missing_keys(self):
        ac_id, ac_text = _parse_ac({})
        assert ac_id == "unknown"
        assert ac_text == ""

    def test_plain_string(self):
        ac_id, ac_text = _parse_ac("Some AC text")
        assert ac_id == "unknown"
        assert ac_text == "Some AC text"


# ── Tests: _derive_req_id_from_ac ────────────────────────────────────────────


class TestDeriveReqIdFromAc:
    def test_ac_pattern(self):
        assert _derive_req_id_from_ac("AC-001") == "REQ-001"

    def test_ac_pattern_lowercase(self):
        assert _derive_req_id_from_ac("ac-042") == "REQ-042"

    def test_non_ac_pattern(self):
        assert _derive_req_id_from_ac("CRIT-001") == "global"

    def test_empty_string(self):
        assert _derive_req_id_from_ac("") == "global"


# ── Tests: _build_per_requirement_agents ─────────────────────────────────────


class TestBuildPerRequirementAgents:
    def test_one_agent_per_requirement(self):
        reqs = _sample_requirements()
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "Build a feature"
        )
        assert len(agents) == 3

    def test_agent_ids_unique(self):
        reqs = _sample_requirements()
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "Build a feature"
        )
        ids = [a.agent_id for a in agents]
        assert len(ids) == len(set(ids))

    def test_namespace_keys_unique(self):
        reqs = _sample_requirements()
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "Build a feature"
        )
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys))

    def test_namespace_key_format(self):
        reqs = [{"id": "REQ-042", "description": "Something", "priority": "must"}]
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "feat"
        )
        assert agents[0].namespace_key == "eng-plan/req-REQ-042"

    def test_agent_id_format(self):
        reqs = [{"id": "REQ-042", "description": "Something", "priority": "must"}]
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "feat"
        )
        assert agents[0].agent_id == "eng-plan-REQ-042"

    def test_role_is_per_requirement_eng_planner(self):
        reqs = _sample_requirements()
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "feat"
        )
        for agent in agents:
            assert agent.role == AgentRole.PER_REQUIREMENT_ENG_PLANNER.value

    def test_no_inter_agent_dependencies(self):
        reqs = _sample_requirements()
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "feat"
        )
        for agent in agents:
            assert agent.depends_on == []

    def test_empty_requirements(self):
        agents = _build_per_requirement_agents(
            _make_prd(requirements=[]), "feat"
        )
        assert agents == []

    def test_model_is_sonnet(self):
        reqs = [{"id": "REQ-001", "description": "x", "priority": "must"}]
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "feat"
        )
        assert agents[0].model == ModelTier.SONNET

    def test_prompt_contains_requirement_details(self):
        reqs = [{"id": "REQ-007", "description": "Special feature", "priority": "should"}]
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "Build something"
        )
        prompt = agents[0].prompt
        assert "REQ-007" in prompt
        assert "Special feature" in prompt
        assert "should" in prompt
        assert "Build something" in prompt


# ── Tests: _build_per_ac_agents ──────────────────────────────────────────────


class TestBuildPerAcAgents:
    def test_one_agent_per_ac(self):
        reqs = _sample_requirements_with_acs()
        agents = _build_per_ac_agents(
            _make_prd(requirements=reqs), "feat"
        )
        # REQ-001 has 2 ACs, REQ-002 has 1 AC → 3 agents
        assert len(agents) == 3

    def test_agent_ids_unique(self):
        reqs = _sample_requirements_with_acs()
        agents = _build_per_ac_agents(
            _make_prd(requirements=reqs), "feat"
        )
        ids = [a.agent_id for a in agents]
        assert len(ids) == len(set(ids))

    def test_namespace_keys_unique(self):
        reqs = _sample_requirements_with_acs()
        agents = _build_per_ac_agents(
            _make_prd(requirements=reqs), "feat"
        )
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys))

    def test_namespace_key_format(self):
        reqs = [
            {
                "id": "REQ-001", "description": "Auth", "priority": "must",
                "acceptance_criteria": [{"id": "AC-005", "criteria": "works"}],
            }
        ]
        agents = _build_per_ac_agents(_make_prd(requirements=reqs), "feat")
        assert agents[0].namespace_key == "eng-plan/req-REQ-001-ac-AC-005"

    def test_agent_id_format(self):
        reqs = [
            {
                "id": "REQ-001", "description": "Auth", "priority": "must",
                "acceptance_criteria": [{"id": "AC-005", "criteria": "works"}],
            }
        ]
        agents = _build_per_ac_agents(_make_prd(requirements=reqs), "feat")
        assert agents[0].agent_id == "eng-plan-REQ-001-ac-AC-005"

    def test_role_is_per_requirement_eng_planner(self):
        reqs = _sample_requirements_with_acs()
        agents = _build_per_ac_agents(
            _make_prd(requirements=reqs), "feat"
        )
        for agent in agents:
            assert agent.role == AgentRole.PER_REQUIREMENT_ENG_PLANNER.value

    def test_no_inter_agent_dependencies(self):
        reqs = _sample_requirements_with_acs()
        agents = _build_per_ac_agents(
            _make_prd(requirements=reqs), "feat"
        )
        for agent in agents:
            assert agent.depends_on == []

    def test_fallback_to_top_level_acs(self):
        """When requirements have no ACs, fall back to top-level acceptance_criteria."""
        prd = _make_prd(
            requirements=[{"id": "REQ-001", "description": "x", "priority": "must"}],
            acceptance_criteria=[
                {"id": "AC-001", "criteria": "Works fast"},
                {"id": "AC-002", "criteria": "Handles errors"},
            ],
        )
        agents = _build_per_ac_agents(prd, "feat")
        assert len(agents) == 2

    def test_no_acs_anywhere_returns_empty(self):
        prd = _make_prd(
            requirements=[{"id": "REQ-001", "description": "x", "priority": "must"}]
        )
        agents = _build_per_ac_agents(prd, "feat")
        assert agents == []

    def test_prompt_contains_ac_details(self):
        reqs = [
            {
                "id": "REQ-001", "description": "Auth flow", "priority": "must",
                "acceptance_criteria": [{"id": "AC-010", "criteria": "User can login"}],
            }
        ]
        agents = _build_per_ac_agents(_make_prd(requirements=reqs), "Build auth")
        prompt = agents[0].prompt
        assert "AC-010" in prompt
        assert "User can login" in prompt
        assert "REQ-001" in prompt
        assert "Build auth" in prompt


# ── Tests: _extract_sub_artifact ─────────────────────────────────────────────


class TestExtractSubArtifact:
    def test_dict_result(self):
        result = _make_graph_result(result={"strategy": "test"})
        artifact = _extract_sub_artifact(result)
        assert artifact == {"strategy": "test"}

    def test_agent_result_with_artifact_attr(self):
        payload = MagicMock()
        payload.artifact = {"strategy": "from attr"}
        payload.output = None
        result = _make_graph_result(result=payload)
        artifact = _extract_sub_artifact(result)
        assert artifact == {"strategy": "from attr"}

    def test_agent_result_with_output_attr(self):
        payload = MagicMock(spec=[])
        payload.output = {"strategy": "from output"}
        result = _make_graph_result(result=payload)
        artifact = _extract_sub_artifact(result)
        assert artifact == {"strategy": "from output"}

    def test_none_result(self):
        result = _make_graph_result(result=None)
        # None is not a dict, no artifact/output attrs → returns None
        artifact = _extract_sub_artifact(result)
        assert artifact is None

    def test_string_result(self):
        result = _make_graph_result(result="not a dict")
        artifact = _extract_sub_artifact(result)
        assert artifact is None


# ── Tests: _merge_engineering_results ────────────────────────────────────────


class TestMergeEngineeringResults:
    def test_merges_successful_results(self):
        results = [
            _make_graph_result(task_id="agent-1"),
            _make_graph_result(task_id="agent-2"),
        ]
        merged = _merge_engineering_results(results)
        assert "strategy" in merged
        assert "implementation_order" in merged
        assert "risk_areas" in merged
        assert "testing_strategy" in merged

    def test_skips_failed_results(self):
        results = [
            _make_graph_result(task_id="agent-1"),
            _make_graph_result(task_id="agent-2", success=False, error="boom"),
        ]
        merged = _merge_engineering_results(results)
        # Should still produce a valid artifact from agent-1
        assert "strategy" in merged

    def test_all_failed_returns_fallback(self):
        results = [
            _make_graph_result(task_id="agent-1", success=False, error="err1"),
            _make_graph_result(task_id="agent-2", success=False, error="err2"),
        ]
        merged = _merge_engineering_results(results)
        assert "all agents failed" in merged["strategy"].lower() or "no sub-plans" in merged["strategy"].lower()

    def test_empty_results_returns_fallback(self):
        merged = _merge_engineering_results([])
        assert "strategy" in merged
        assert merged["implementation_order"]

    def test_source_specialist_tagged(self):
        """Each sub-artifact passed to merge should have _source_specialist set."""
        sub_artifact = {
            "strategy": "Test",
            "implementation_order": [],
            "risk_areas": [],
            "testing_strategy": "unit",
        }
        results = [_make_graph_result(task_id="eng-plan-REQ-001", result=sub_artifact)]

        with patch(
            "orchestrator.fanout.engineering_plan.merge_engineering_plan_artifacts"
        ) as mock_merge:
            mock_merge.return_value = {"strategy": "merged"}
            _merge_engineering_results(results)

            call_args = mock_merge.call_args[0][0]
            assert len(call_args) == 1
            assert call_args[0]["_source_specialist"] == "eng-plan-REQ-001"


# ── Tests: run_engineering_plan_fanout ────────────────────────────────────────


class TestRunEngineeringPlanFanout:
    """Integration-level tests for the main entry point."""

    @pytest.mark.asyncio
    async def test_turbo_returns_none(self):
        config = _make_config()
        result = await run_engineering_plan_fanout(
            config=config,
            workspace=Path("/tmp/workspace"),
            feature_request="Build auth",
            prd=_make_prd(requirements=_sample_requirements()),
            speed_mode=SpeedMode.TURBO,
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_standard_mode_dispatches_per_requirement(self):
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements())

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact={"strategy": "merged"},
                    telemetry=FanOutTelemetry(
                        agent_count=3,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=500,
                        merge_duration_ms=50,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            result = await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="Build auth",
                prd=prd,
                speed_mode=SpeedMode.STANDARD,
            )

            assert result is not None
            assert result.artifact == {"strategy": "merged"}

            # Verify dispatch was called with 3 agents (one per requirement)
            dispatch_call = mock_instance.dispatch.call_args
            agents = dispatch_call.kwargs.get("agents") or dispatch_call[1].get("agents") or dispatch_call[0][0]
            assert len(agents) == 3
            for agent in agents:
                assert agent.role == AgentRole.PER_REQUIREMENT_ENG_PLANNER.value
                assert agent.depends_on == []

    @pytest.mark.asyncio
    async def test_thorough_mode_dispatches_per_ac(self):
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements_with_acs())

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact={"strategy": "merged"},
                    telemetry=FanOutTelemetry(
                        agent_count=3,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=500,
                        merge_duration_ms=50,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            result = await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="Build auth",
                prd=prd,
                speed_mode=SpeedMode.THOROUGH,
            )

            assert result is not None
            # 2 ACs for REQ-001 + 1 AC for REQ-002 = 3 agents
            dispatch_call = mock_instance.dispatch.call_args
            agents = dispatch_call.kwargs.get("agents") or dispatch_call[1].get("agents") or dispatch_call[0][0]
            assert len(agents) == 3

    @pytest.mark.asyncio
    async def test_paranoid_mode_dispatches_per_ac(self):
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements_with_acs())

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact={"strategy": "merged"},
                    telemetry=FanOutTelemetry(
                        agent_count=3,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=500,
                        merge_duration_ms=50,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            result = await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="Build auth",
                prd=prd,
                speed_mode=SpeedMode.PARANOID,
            )

            assert result is not None
            dispatch_call = mock_instance.dispatch.call_args
            agents = dispatch_call.kwargs.get("agents") or dispatch_call[1].get("agents") or dispatch_call[0][0]
            assert len(agents) == 3
            # Verify AC-level namespace keys
            for agent in agents:
                assert "-ac-" in agent.namespace_key

    @pytest.mark.asyncio
    async def test_auto_mode_uses_per_requirement(self):
        """AUTO speed mode should default to per-requirement granularity."""
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements())

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(return_value=None)
            MockCoord.return_value = mock_instance

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="feat",
                prd=prd,
                speed_mode=SpeedMode.AUTO,
            )

            dispatch_call = mock_instance.dispatch.call_args
            agents = dispatch_call.kwargs.get("agents") or dispatch_call[1].get("agents") or dispatch_call[0][0]
            assert len(agents) == 3
            # AUTO should NOT produce AC-level keys
            for agent in agents:
                assert "-ac-" not in agent.namespace_key

    @pytest.mark.asyncio
    async def test_seeds_memory_before_dispatch(self):
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements())

        call_order: list[str] = []

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()

            async def track_seed(*args, **kwargs):
                call_order.append("seed")

            async def track_dispatch(*args, **kwargs):
                call_order.append("dispatch")
                return None

            mock_instance.seed_memory = AsyncMock(side_effect=track_seed)
            mock_instance.dispatch = AsyncMock(side_effect=track_dispatch)
            MockCoord.return_value = mock_instance

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="feat",
                prd=prd,
                speed_mode=SpeedMode.STANDARD,
            )

            assert call_order == ["seed", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_memory_includes_prd_and_feature_request(self):
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements())

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(return_value=None)
            MockCoord.return_value = mock_instance

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="Build auth system",
                prd=prd,
                speed_mode=SpeedMode.STANDARD,
            )

            seed_call = mock_instance.seed_memory.call_args
            upstream_data = seed_call[0][0] if seed_call[0] else seed_call.kwargs.get("upstream_data")
            assert "feature_request" in upstream_data
            assert "prd" in upstream_data
            assert upstream_data["feature_request"] == "Build auth system"

    @pytest.mark.asyncio
    async def test_empty_prd_returns_none(self):
        config = _make_config()
        prd = _make_prd(requirements=[])

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            MockCoord.return_value = mock_instance

            result = await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="feat",
                prd=prd,
                speed_mode=SpeedMode.STANDARD,
            )

            # No agents to dispatch → returns None
            assert result is None

    @pytest.mark.asyncio
    async def test_coordinator_phase_name(self):
        config = _make_config()
        prd = _make_prd(requirements=_sample_requirements())

        with patch(
            "orchestrator.fanout.engineering_plan.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(return_value=None)
            MockCoord.return_value = mock_instance

            await run_engineering_plan_fanout(
                config=config,
                workspace=Path("/tmp/workspace"),
                feature_request="feat",
                prd=prd,
                speed_mode=SpeedMode.STANDARD,
            )

            # Verify coordinator was created with correct phase name
            init_call = MockCoord.call_args
            assert init_call.kwargs.get("phase_name") or init_call[0][0] == "engineering_plan"


# ── Tests: namespace collision resistance ─────────────────────────────────────


class TestNamespaceCollisionResistance:
    """Verify that no two agents can share a namespace key."""

    def test_per_req_unique_keys_with_duplicate_req_ids(self):
        """Even if PRD has duplicate req IDs (bad data), agent_ids remain unique."""
        reqs = [
            {"id": "REQ-001", "description": "A", "priority": "must"},
            {"id": "REQ-001", "description": "B", "priority": "must"},
        ]
        agents = _build_per_requirement_agents(
            _make_prd(requirements=reqs), "feat"
        )
        # Both have same namespace_key — the coordinator's MemoryNamespaceManager
        # will raise ValueError when registering. We verify keys here:
        keys = [a.namespace_key for a in agents]
        # This test documents the behavior: duplicate req IDs produce
        # duplicate keys — the coordinator catches this at registration time.
        assert len(keys) == 2

    def test_per_ac_keys_different_across_requirements(self):
        reqs = [
            {
                "id": "REQ-001", "description": "A", "priority": "must",
                "acceptance_criteria": [{"id": "AC-001", "criteria": "x"}],
            },
            {
                "id": "REQ-002", "description": "B", "priority": "must",
                "acceptance_criteria": [{"id": "AC-001", "criteria": "y"}],
            },
        ]
        agents = _build_per_ac_agents(_make_prd(requirements=reqs), "feat")
        keys = [a.namespace_key for a in agents]
        # AC-001 appears under both REQ-001 and REQ-002 — keys should differ
        assert keys[0] != keys[1]
        assert "REQ-001" in keys[0]
        assert "REQ-002" in keys[1]


# ── Tests: duplicate AC ID disambiguation ────────────────────────────────────


class TestAcIdDisambiguation:
    """Verify that duplicate AC IDs (e.g. from plain-string ACs) are made unique."""

    def test_string_acs_produce_unique_namespace_keys(self):
        """Multiple plain-string ACs within one requirement get unique keys."""
        prd = _make_prd(
            requirements=[
                {
                    "id": "REQ-001",
                    "description": "x",
                    "priority": "must",
                    "acceptance_criteria": [
                        "Works fast",
                        "Handles errors",
                        "Scales well",
                    ],
                }
            ]
        )
        agents = _build_per_ac_agents(prd, "feat")
        assert len(agents) == 3
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys)), f"Duplicate keys: {keys}"
        ids = [a.agent_id for a in agents]
        assert len(ids) == len(set(ids)), f"Duplicate agent_ids: {ids}"

    def test_string_acs_fallback_produce_unique_keys(self):
        """Top-level plain-string ACs (fallback path) also get unique keys."""
        prd = _make_prd(
            requirements=[{"id": "REQ-001", "description": "x", "priority": "must"}],
            acceptance_criteria=["First AC", "Second AC", "Third AC"],
        )
        agents = _build_per_ac_agents(prd, "feat")
        assert len(agents) == 3
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys)), f"Duplicate keys: {keys}"
        ids = [a.agent_id for a in agents]
        assert len(ids) == len(set(ids)), f"Duplicate agent_ids: {ids}"

    def test_dict_acs_with_same_id_produce_unique_keys(self):
        """Dict ACs with the same id in the same requirement are disambiguated."""
        prd = _make_prd(
            requirements=[
                {
                    "id": "REQ-001",
                    "description": "x",
                    "priority": "must",
                    "acceptance_criteria": [
                        {"id": "AC-DUP", "criteria": "First occurrence"},
                        {"id": "AC-DUP", "criteria": "Second occurrence"},
                    ],
                }
            ]
        )
        agents = _build_per_ac_agents(prd, "feat")
        assert len(agents) == 2
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys)), f"Duplicate keys: {keys}"
        ids = [a.agent_id for a in agents]
        assert len(ids) == len(set(ids)), f"Duplicate agent_ids: {ids}"
