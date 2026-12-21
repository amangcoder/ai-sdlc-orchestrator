"""Unit tests for UXFanOut — UX-phase fan-out coordinator."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutDispatchResult,
)
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.fanout.ux import (
    _build_agent_specs,
    _build_requirements_summary,
    _extract_requirements,
    _extract_sub_artifact,
    _merge_fn,
    run_ux_fanout,
)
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


def _make_prd(num_requirements: int = 3) -> dict[str, Any]:
    """Build a minimal PRD dict with the given number of requirements."""
    reqs = []
    for i in range(1, num_requirements + 1):
        reqs.append(
            {
                "id": f"REQ-{i:03d}",
                "description": f"Requirement {i} description",
                "priority": "must" if i <= 2 else "should",
            }
        )
    return {
        "title": "Test PRD",
        "overview": "Test overview",
        "goals": ["Goal 1", "Goal 2"],
        "requirements": reqs,
    }


def _make_graph_result(
    task_id: str,
    success: bool = True,
    result: Any = None,
    error: str | None = None,
) -> GraphExecutionResult:
    return GraphExecutionResult(
        task_id=task_id,
        success=success,
        result=result,
        error=error,
        duration_ms=100.0,
    )


def _make_ux_sub_artifact(
    source_specialist: str,
    flow_id: str = "FLOW-1",
    flow_name: str = "Test Flow",
    req_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Build a minimal UX sub-artifact that passes merge validation."""
    return {
        "_source_specialist": source_specialist,
        "flows": [
            {
                "id": flow_id,
                "name": flow_name,
                "entry_point": "/test",
                "requirements": req_ids or ["REQ-001"],
                "steps": [
                    {"step": 1, "action": "click", "ui_response": "show dialog"}
                ],
                "alternate_flows": [],
            }
        ],
        "components": [
            {
                "name": f"Component-{source_specialist}",
                "type": "container",
                "responsibility": "Test component",
                "states": {"default": "idle"},
                "children": [],
            }
        ],
        "responsive_behavior": {
            "mobile": "stack layout",
            "desktop": "side-by-side",
        },
    }


# ── _extract_requirements tests ──────────────────────────────────────────────


class TestExtractRequirements:
    def test_returns_requirements_list(self):
        prd = _make_prd(3)
        reqs = _extract_requirements(prd)
        assert len(reqs) == 3
        assert reqs[0]["id"] == "REQ-001"

    def test_empty_requirements(self):
        prd = {"requirements": []}
        assert _extract_requirements(prd) == []

    def test_missing_requirements_key(self):
        prd = {"title": "No requirements"}
        assert _extract_requirements(prd) == []

    def test_non_list_requirements(self):
        prd = {"requirements": "invalid"}
        assert _extract_requirements(prd) == []

    def test_fallback_to_acceptance_criteria_when_requirements_missing(self):
        """When 'requirements' key is missing, fall back to 'acceptance_criteria'."""
        prd = {
            "acceptance_criteria": [
                {"id": "AC-001", "criteria": "Login works"},
                {"id": "AC-002", "criteria": "Logout works"},
            ]
        }
        reqs = _extract_requirements(prd)
        assert len(reqs) == 2
        assert reqs[0]["id"] == "AC-001"

    def test_fallback_to_acceptance_criteria_when_requirements_empty(self):
        """When 'requirements' is empty, fall back to 'acceptance_criteria'."""
        prd = {
            "requirements": [],
            "acceptance_criteria": [
                {"id": "AC-001", "criteria": "Feature works"},
            ]
        }
        reqs = _extract_requirements(prd)
        assert len(reqs) == 1
        assert reqs[0]["id"] == "AC-001"

    def test_fallback_to_acceptance_criteria_when_requirements_not_list(self):
        """When 'requirements' is not a list, fall back to 'acceptance_criteria'."""
        prd = {
            "requirements": "not a list",
            "acceptance_criteria": [
                {"id": "AC-001", "criteria": "Works"},
            ]
        }
        reqs = _extract_requirements(prd)
        assert len(reqs) == 1
        assert reqs[0]["id"] == "AC-001"

    def test_empty_acceptance_criteria_fallback_returns_empty(self):
        """When both requirements and acceptance_criteria are empty/missing, return empty."""
        prd = {"title": "No requirements or ACs"}
        assert _extract_requirements(prd) == []

    def test_requirements_preferred_over_acceptance_criteria(self):
        """When both requirements and acceptance_criteria exist, prefer requirements."""
        prd = {
            "requirements": [
                {"id": "REQ-001", "description": "Requirement", "priority": "must"}
            ],
            "acceptance_criteria": [
                {"id": "AC-001", "criteria": "AC text"}
            ]
        }
        reqs = _extract_requirements(prd)
        assert len(reqs) == 1
        assert reqs[0]["id"] == "REQ-001"


# ── _build_requirements_summary tests ────────────────────────────────────────


class TestBuildRequirementsSummary:
    def test_includes_all_requirements(self):
        prd = _make_prd(3)
        summary = _build_requirements_summary(prd["requirements"])
        assert "REQ-001" in summary
        assert "REQ-002" in summary
        assert "REQ-003" in summary

    def test_includes_priority(self):
        prd = _make_prd(1)
        summary = _build_requirements_summary(prd["requirements"])
        assert "(must)" in summary

    def test_empty_requirements(self):
        summary = _build_requirements_summary([])
        assert summary == ""


# ── _build_agent_specs tests ─────────────────────────────────────────────────


class TestBuildAgentSpecs:
    def test_one_agent_per_requirement(self):
        prd = _make_prd(3)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        assert len(specs) == 3

    def test_agent_ids_are_unique(self):
        prd = _make_prd(5)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        agent_ids = [s.agent_id for s in specs]
        assert len(agent_ids) == len(set(agent_ids))

    def test_namespace_keys_are_unique(self):
        prd = _make_prd(5)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        ns_keys = [s.namespace_key for s in specs]
        assert len(ns_keys) == len(set(ns_keys))

    def test_namespace_key_pattern(self):
        prd = _make_prd(2)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        assert specs[0].namespace_key == "ux/req-req-001"
        assert specs[1].namespace_key == "ux/req-req-002"

    def test_agent_id_pattern(self):
        prd = _make_prd(1)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        assert specs[0].agent_id == "ux-req-001"

    def test_role_is_per_requirement_ux_agent(self):
        prd = _make_prd(2)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        for spec in specs:
            assert spec.role == AgentRole.PER_REQUIREMENT_UX_AGENT.value

    def test_model_is_sonnet(self):
        prd = _make_prd(1)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        assert specs[0].model == ModelTier.SONNET

    def test_no_dependencies(self):
        prd = _make_prd(3)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Test feature",
            prd_requirements_summary="summary",
        )
        for spec in specs:
            assert spec.depends_on == []

    def test_prompt_contains_requirement_info(self):
        prd = _make_prd(1)
        specs = _build_agent_specs(
            requirements=prd["requirements"],
            feature_request="Build a widget",
            prd_requirements_summary="summary text",
        )
        prompt = specs[0].prompt
        assert "REQ-001" in prompt
        assert "Requirement 1 description" in prompt
        assert "Build a widget" in prompt
        assert "summary text" in prompt
        assert "ux/req-req-001" in prompt


# ── _extract_sub_artifact tests ──────────────────────────────────────────────


class TestExtractSubArtifact:
    def test_dict_result(self):
        result = _make_graph_result(
            "ux-req-001",
            result={"flows": [], "components": []},
        )
        assert _extract_sub_artifact(result) == {"flows": [], "components": []}

    def test_json_string_result(self):
        data = {"flows": [{"id": "FLOW-1"}]}
        result = _make_graph_result("ux-req-001", result=json.dumps(data))
        assert _extract_sub_artifact(result) == data

    def test_json_in_markdown(self):
        json_str = json.dumps({"flows": []})
        markdown = f"Here is the result:\n```json\n{json_str}\n```"
        result = _make_graph_result("ux-req-001", result=markdown)
        assert _extract_sub_artifact(result) == {"flows": []}

    def test_agent_result_object_with_output(self):
        agent_result = MagicMock()
        agent_result.output = {"flows": [], "components": []}
        result = _make_graph_result("ux-req-001", result=agent_result)
        assert _extract_sub_artifact(result) == {"flows": [], "components": []}

    def test_unparseable_returns_none(self):
        result = _make_graph_result("ux-req-001", result="not json at all")
        assert _extract_sub_artifact(result) is None

    def test_none_result_returns_none(self):
        result = _make_graph_result("ux-req-001", result=None)
        assert _extract_sub_artifact(result) is None

    def test_integer_result_returns_none(self):
        result = _make_graph_result("ux-req-001", result=42)
        assert _extract_sub_artifact(result) is None


# ── _merge_fn tests ──────────────────────────────────────────────────────────


class TestMergeFn:
    @pytest.mark.asyncio
    async def test_merges_successful_results(self):
        results = [
            _make_graph_result(
                "ux-req-001",
                result=_make_ux_sub_artifact("ux-req-001", "FLOW-1", "Flow A"),
            ),
            _make_graph_result(
                "ux-req-002",
                result=_make_ux_sub_artifact("ux-req-002", "FLOW-2", "Flow B"),
            ),
        ]
        merged = await _merge_fn(results)
        assert "flows" in merged
        assert len(merged["flows"]) == 2
        assert "components" in merged
        assert "merge_metadata" in merged

    @pytest.mark.asyncio
    async def test_skips_failed_results(self):
        results = [
            _make_graph_result(
                "ux-req-001",
                result=_make_ux_sub_artifact("ux-req-001", "FLOW-1", "Flow A"),
            ),
            _make_graph_result(
                "ux-req-002",
                success=False,
                error="Agent crashed",
            ),
        ]
        merged = await _merge_fn(results)
        assert len(merged["flows"]) == 1

    @pytest.mark.asyncio
    async def test_raises_when_all_failed(self):
        results = [
            _make_graph_result(
                "ux-req-001",
                success=False,
                error="Fail",
            ),
        ]
        with pytest.raises(ValueError, match="no successful sub-artifacts"):
            await _merge_fn(results)

    @pytest.mark.asyncio
    async def test_skips_unparseable_results(self):
        results = [
            _make_graph_result("ux-req-001", result="not json"),
            _make_graph_result(
                "ux-req-002",
                result=_make_ux_sub_artifact("ux-req-002", "FLOW-1", "Flow A"),
            ),
        ]
        merged = await _merge_fn(results)
        assert len(merged["flows"]) == 1


# ── run_ux_fanout tests ──────────────────────────────────────────────────────


class TestRunUxFanout:
    @pytest.mark.asyncio
    async def test_raises_on_empty_prd(self):
        config = _make_config()
        with pytest.raises(ValueError, match="no requirements"):
            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="test",
                prd={"requirements": []},
            )

    @pytest.mark.asyncio
    async def test_returns_none_on_turbo(self):
        config = _make_config(speed_mode=SpeedMode.TURBO)
        prd = _make_prd(2)

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(return_value=None)
            MockCoord.return_value = mock_instance

            result = await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="test",
                prd=prd,
            )
            assert result is None

    @pytest.mark.asyncio
    async def test_dispatches_one_agent_per_requirement(self):
        config = _make_config()
        prd = _make_prd(3)

        merged_artifact = {
            "flows": [
                {
                    "id": "FLOW-1",
                    "name": "F1",
                    "entry_point": "/test",
                    "requirements": ["REQ-001"],
                    "steps": [{"step": 1, "action": "a", "ui_response": "b"}],
                    "alternate_flows": [],
                }
            ],
            "components": [],
            "responsive_behavior": {},
        }

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact=merged_artifact,
                    telemetry=FanOutTelemetry(
                        agent_count=3,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=500.0,
                        merge_duration_ms=50.0,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            result = await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build something",
                prd=prd,
            )

            # Verify coordinator was constructed with correct phase name
            MockCoord.assert_called_once()
            call_kwargs = MockCoord.call_args
            assert call_kwargs[1]["phase_name"] == "ux"

            # Verify dispatch was called with 3 agents
            dispatch_call = mock_instance.dispatch.call_args
            agents = dispatch_call[1]["agents"]
            assert len(agents) == 3

            # Verify all agents have no dependencies (single wave)
            for agent in agents:
                assert agent.depends_on == []
                assert agent.role == AgentRole.PER_REQUIREMENT_UX_AGENT.value

            # Verify result is the merged artifact
            assert result == merged_artifact

    @pytest.mark.asyncio
    async def test_seeds_memory_before_dispatch(self):
        config = _make_config()
        prd = _make_prd(1)

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact={"flows": [], "components": []},
                    telemetry=FanOutTelemetry(
                        agent_count=1,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=100.0,
                        merge_duration_ms=10.0,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="test",
                prd=prd,
            )

            # Verify seed_memory was called
            mock_instance.seed_memory.assert_called_once()
            seed_data = mock_instance.seed_memory.call_args[0][0]
            assert "feature_request" in seed_data
            assert "prd_requirements" in seed_data
            assert "prd_goals" in seed_data

    @pytest.mark.asyncio
    async def test_agent_namespace_keys_follow_pattern(self):
        config = _make_config()
        prd = _make_prd(2)

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact={"flows": [], "components": []},
                    telemetry=FanOutTelemetry(
                        agent_count=2,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=100.0,
                        merge_duration_ms=10.0,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="test",
                prd=prd,
            )

            agents = mock_instance.dispatch.call_args[1]["agents"]
            ns_keys = {a.namespace_key for a in agents}
            assert ns_keys == {"ux/req-req-001", "ux/req-req-002"}
            # No collisions
            assert len(ns_keys) == 2

    @pytest.mark.asyncio
    async def test_passes_run_logger_to_coordinator(self):
        config = _make_config()
        prd = _make_prd(1)
        mock_logger = MagicMock()

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoord:
            mock_instance = MagicMock()
            mock_instance.seed_memory = AsyncMock()
            mock_instance.dispatch = AsyncMock(
                return_value=FanOutDispatchResult(
                    artifact={"flows": [], "components": []},
                    telemetry=FanOutTelemetry(
                        agent_count=1,
                        per_agent_duration_ms={},
                        wave_count=1,
                        total_phase_duration_ms=100.0,
                        merge_duration_ms=10.0,
                    ),
                    results=[],
                )
            )
            MockCoord.return_value = mock_instance

            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="test",
                prd=prd,
                run_logger=mock_logger,
            )

            call_kwargs = MockCoord.call_args[1]
            assert call_kwargs["run_logger"] is mock_logger
