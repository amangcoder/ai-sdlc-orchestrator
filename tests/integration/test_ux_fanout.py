"""Integration tests for the UX fan-out phase.

Verifies:
- Per-requirement parallel agents (no inter-requirement dependencies)
- Correct ``ux/req-*`` namespace keys (no collisions)
- Seed-before-dispatch ordering (seed/ux entries exist before dispatch)
- Merge produces schema-valid ``ux.json``

All tests use mocked ``invoke_agent`` and claude-flow memory calls — no live LLM
invocations.  Covers AC-018 invariants for the UX phase.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import FanOutAgentSpec, FanOutCoordinator
from orchestrator.fanout.merge import merge_ux_artifacts, validate_merged_artifact
from orchestrator.fanout.ux import (
    _build_agent_specs,
    _extract_requirements,
    run_ux_fanout,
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


def _make_prd(num_reqs: int = 4) -> dict[str, Any]:
    """Build a PRD dict with the specified number of requirements."""
    requirements: list[dict[str, Any]] = []
    for i in range(1, num_reqs + 1):
        requirements.append({
            "id": f"REQ-{i:03d}",
            "description": f"Requirement {i} for the feature implementation",
            "priority": "must-have",
        })

    return {
        "title": "Test Feature PRD",
        "overview": "A test PRD for UX integration testing.",
        "goals": ["Goal 1", "Goal 2"],
        "requirements": requirements,
    }


def _make_ux_sub_artifact(req_id: str) -> dict[str, Any]:
    """Build a valid UX sub-artifact for merge testing."""
    safe_id = req_id.lower().replace(" ", "-")
    return {
        "flows": [
            {
                "id": f"FLOW-{safe_id.replace('req-', '')}",
                "name": f"Flow for {req_id}",
                "entry_point": f"/page/{safe_id}",
                "requirements": [req_id],
                "steps": [
                    {"step": 1, "action": "User opens page", "ui_response": "Page loads"},
                ],
                "alternate_flows": [
                    {"trigger": "Error occurs", "response": "Show error message"},
                ],
            }
        ],
        "components": [
            {
                "name": f"{req_id}Component",
                "type": "container",
                "responsibility": f"Container for {req_id}",
                "states": {"default": "Idle", "loading": "Loading..."},
                "children": [],
            }
        ],
        "responsive_behavior": {
            "mobile": f"Stack layout for {req_id}",
            "desktop": f"Side-by-side layout for {req_id}",
        },
        "_source_specialist": f"ux-{safe_id}",
    }


# ── Per-requirement parallel agents ─────────────────────────────────────────


class TestPerRequirementAgents:
    """Verify that one UX agent is spawned per requirement."""

    def test_agent_count_matches_requirement_count(self) -> None:
        """4 requirements → 4 UX agent specs."""
        prd = _make_prd(num_reqs=4)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        assert len(agents) == 4

    def test_single_requirement(self) -> None:
        """1 requirement → 1 UX agent spec."""
        prd = _make_prd(num_reqs=1)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        assert len(agents) == 1

    def test_many_requirements(self) -> None:
        """10 requirements → 10 UX agent specs."""
        prd = _make_prd(num_reqs=10)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        assert len(agents) == 10

    def test_no_inter_requirement_dependencies(self) -> None:
        """UX agents have no inter-dependencies (all in single wave)."""
        prd = _make_prd(num_reqs=5)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        for agent in agents:
            assert agent.depends_on == []

    def test_all_agents_use_ux_role(self) -> None:
        """All UX agents use PER_REQUIREMENT_UX_AGENT role."""
        prd = _make_prd(num_reqs=3)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        for agent in agents:
            assert agent.role == AgentRole.PER_REQUIREMENT_UX_AGENT.value

    def test_agent_ids_contain_req_reference(self) -> None:
        """Agent IDs should reference the requirement."""
        prd = _make_prd(num_reqs=2)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        for agent in agents:
            assert agent.agent_id.startswith("ux-")


# ── Namespace key tests ──────────────────────────────────────────────────────


class TestUXNamespaceKeys:
    """Verify ux/req-* namespace keys and uniqueness."""

    def test_namespace_keys_use_ux_req_prefix(self) -> None:
        """All UX agent namespace keys must start with 'ux/req-'."""
        prd = _make_prd(num_reqs=4)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        for agent in agents:
            assert agent.namespace_key.startswith("ux/req-"), (
                f"Expected 'ux/req-' prefix, got '{agent.namespace_key}'"
            )

    def test_no_namespace_key_collisions(self) -> None:
        """All UX agents must have unique namespace keys."""
        prd = _make_prd(num_reqs=8)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        keys = [a.namespace_key for a in agents]
        assert len(keys) == len(set(keys)), f"Duplicate namespace keys: {keys}"

    def test_namespace_keys_are_lowercase(self) -> None:
        """Namespace keys should be lowercased for consistency."""
        prd = _make_prd(num_reqs=3)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="feature",
            prd_requirements_summary="summary",
        )
        for agent in agents:
            assert agent.namespace_key == agent.namespace_key.lower()


# ── Seed-before-dispatch ordering ────────────────────────────────────────────


class TestUXSeedBeforeDispatch:
    """Verify seed/ux entries are written before agent dispatch."""

    @pytest.mark.asyncio
    async def test_seed_called_before_dispatch(self) -> None:
        """seed_memory must be called before dispatch."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)
        call_order: list[str] = []

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord

            async def _track_seed(*a: Any, **kw: Any) -> None:
                call_order.append("seed_memory")

            async def _track_dispatch(*a: Any, **kw: Any) -> None:
                call_order.append("dispatch")
                return MagicMock(artifact={"flows": [], "components": []})

            mock_coord.seed_memory.side_effect = _track_seed
            mock_coord.dispatch.side_effect = _track_dispatch

            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build feature",
                prd=_make_prd(num_reqs=2),
            )

            assert call_order == ["seed_memory", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_contains_feature_request_and_prd_data(self) -> None:
        """Seed must include feature_request and prd-related data."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = MagicMock(
                artifact={"flows": [], "components": []}
            )

            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build dashboard",
                prd=_make_prd(num_reqs=2),
            )

            mock_coord.seed_memory.assert_awaited_once()
            seed_call = mock_coord.seed_memory.call_args
            upstream = seed_call.args[0] if seed_call.args else seed_call.kwargs.get("upstream_data", {})
            assert "feature_request" in upstream
            assert "prd_requirements" in upstream

    @pytest.mark.asyncio
    async def test_seed_prefix_is_seed_ux(self) -> None:
        """The namespace manager generates seed/ux prefix."""
        from orchestrator.fanout.memory_namespace import MemoryNamespaceManager

        mgr = MemoryNamespaceManager(phase="ux")
        assert mgr.seed_prefix() == "seed/ux"


# ── Schema-valid merged artifact ─────────────────────────────────────────────


class TestMergedUXValidation:
    """Verify merged UX artifact passes Pydantic validation."""

    def test_merged_artifact_validates(self) -> None:
        """Merging valid sub-artifacts should produce a schema-valid ux_spec dict."""
        sub_artifacts = [
            _make_ux_sub_artifact("REQ-001"),
            _make_ux_sub_artifact("REQ-002"),
            _make_ux_sub_artifact("REQ-003"),
        ]

        merged = merge_ux_artifacts(sub_artifacts)
        validate_merged_artifact(merged, "ux_spec")

        assert len(merged["flows"]) == 3
        assert len(merged["components"]) == 3
        assert "merge_metadata" in merged

    def test_merged_artifact_deduplicates_flows(self) -> None:
        """Flows with the same name should be deduplicated (first wins)."""
        artifact_1 = _make_ux_sub_artifact("REQ-001")
        artifact_2 = _make_ux_sub_artifact("REQ-002")
        # Give them the same flow name to trigger deduplication
        artifact_2["flows"][0]["name"] = artifact_1["flows"][0]["name"]
        artifact_2["flows"][0]["id"] = artifact_1["flows"][0]["id"]

        merged = merge_ux_artifacts([artifact_1, artifact_2])
        # Only one flow should survive deduplication
        flow_names = [f["name"] for f in merged["flows"]]
        assert len(flow_names) == len(set(flow_names))

    def test_merged_artifact_deduplicates_components(self) -> None:
        """Components with the same name should be deduplicated."""
        artifact_1 = _make_ux_sub_artifact("REQ-001")
        artifact_2 = _make_ux_sub_artifact("REQ-002")
        artifact_2["components"][0]["name"] = artifact_1["components"][0]["name"]

        merged = merge_ux_artifacts([artifact_1, artifact_2])
        comp_names = [c["name"] for c in merged["components"]]
        assert len(comp_names) == len(set(comp_names))

    def test_merged_responsive_behavior_merges(self) -> None:
        """Responsive behavior dicts from all sub-artifacts should be merged."""
        artifact_1 = _make_ux_sub_artifact("REQ-001")
        artifact_1["responsive_behavior"]["tablet"] = "Tablet layout for REQ-001"
        artifact_2 = _make_ux_sub_artifact("REQ-002")

        merged = merge_ux_artifacts([artifact_1, artifact_2])
        assert "mobile" in merged["responsive_behavior"]
        assert "desktop" in merged["responsive_behavior"]
        assert "tablet" in merged["responsive_behavior"]

    def test_merge_metadata_tracks_sources(self) -> None:
        """merge_metadata.source_specialists should list all contributing agents."""
        sub_artifacts = [
            _make_ux_sub_artifact("REQ-001"),
            _make_ux_sub_artifact("REQ-002"),
        ]

        merged = merge_ux_artifacts(sub_artifacts)
        specialists = merged["merge_metadata"]["source_specialists"]
        assert len(specialists) == 2

    def test_empty_sub_artifacts_raises(self) -> None:
        """Merging an empty list should raise ValueError."""
        with pytest.raises(ValueError, match="empty list"):
            merge_ux_artifacts([])


# ── End-to-end fan-out ───────────────────────────────────────────────────────


class TestEndToEndUXFanout:
    """End-to-end UX fan-out with mocked coordinator."""

    @pytest.mark.asyncio
    async def test_turbo_returns_none(self) -> None:
        """Turbo mode skips fan-out entirely."""
        config = _make_config(speed_mode=SpeedMode.TURBO)

        result = await run_ux_fanout(
            config=config,
            workspace=Path("/tmp/test"),
            feature_request="feature",
            prd=_make_prd(num_reqs=2),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_dispatches_correct_agent_count(self) -> None:
        """4 requirements → 4 UX agents dispatched."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = MagicMock(
                artifact={"flows": [], "components": []}
            )

            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=4),
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 4

    @pytest.mark.asyncio
    async def test_no_requirements_raises(self) -> None:
        """PRD with no requirements should raise ValueError."""
        config = _make_config()
        with pytest.raises(ValueError, match="no requirements"):
            await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd={"requirements": []},
            )

    @pytest.mark.asyncio
    async def test_returns_artifact_from_dispatch(self) -> None:
        """Should return the artifact from the dispatch result."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)
        expected_artifact = {"flows": [{"name": "test"}], "components": []}

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = MagicMock(
                artifact=expected_artifact,
            )

            result = await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=2),
            )

            assert result == expected_artifact

    @pytest.mark.asyncio
    async def test_dispatch_result_none_returns_none(self) -> None:
        """When dispatch returns None (turbo fallback), run_ux_fanout returns None."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.ux.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            result = await run_ux_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                prd=_make_prd(num_reqs=2),
            )

            assert result is None


# ── AC-019: Acceptance Criteria Validation ───────────────────────────────────

class TestAC019UXAgentPerRequirement:
    """Verify AC-019: 3 requirements produce 3 UX agents, each writes to ux/req-<id>,
    merge produces valid ux.json
    """

    def test_ac019_three_requirements_three_agents(self) -> None:
        """AC-019 Part 1: 3 requirements produce exactly 3 UX agents."""
        prd = _make_prd(num_reqs=3)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="Build the feature",
            prd_requirements_summary="summary",
        )
        assert len(agents) == 3, "Expected 3 agents for 3 requirements"

    def test_ac019_namespace_keys_use_ux_req_format(self) -> None:
        """AC-019 Part 2: Each agent writes to ux/req-<id> namespace."""
        prd = _make_prd(num_reqs=3)
        reqs = _extract_requirements(prd)
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="Build the feature",
            prd_requirements_summary="summary",
        )
        expected_keys = [
            "ux/req-req-001",
            "ux/req-req-002",
            "ux/req-req-003",
        ]
        actual_keys = [a.namespace_key for a in agents]
        assert actual_keys == expected_keys, (
            f"Expected namespace keys {expected_keys}, got {actual_keys}"
        )

    def test_ac019_merge_produces_valid_ux_json(self) -> None:
        """AC-019 Part 3: Merge produces valid ux.json."""
        prd = _make_prd(num_reqs=3)
        reqs = _extract_requirements(prd)

        # Create sub-artifacts for each requirement
        sub_artifacts = [
            _make_ux_sub_artifact(f"REQ-{i:03d}")
            for i in range(1, 4)
        ]

        # Merge them
        merged = merge_ux_artifacts(sub_artifacts)

        # Validate against UXSpec
        validate_merged_artifact(merged, "ux_spec")

        # Verify structure
        assert "flows" in merged
        assert "components" in merged
        assert "responsive_behavior" in merged
        assert "merge_metadata" in merged
        assert len(merged["flows"]) == 3
        assert len(merged["components"]) == 3

    def test_ac019_complete_workflow(self) -> None:
        """AC-019 Complete workflow: Extract requirements, build agents, merge artifacts."""
        prd = _make_prd(num_reqs=3)

        # Step 1: Extract requirements
        reqs = _extract_requirements(prd)
        assert len(reqs) == 3

        # Step 2: Build agents
        agents = _build_agent_specs(
            requirements=reqs,
            feature_request="Build the feature",
            prd_requirements_summary="summary",
        )
        assert len(agents) == 3

        # Step 3: Verify namespace keys
        for i, agent in enumerate(agents, start=1):
            expected_key = f"ux/req-req-{i:03d}"
            assert agent.namespace_key == expected_key

        # Step 4: Simulate agent execution and merge
        sub_artifacts = [
            _make_ux_sub_artifact(f"REQ-{i:03d}")
            for i in range(1, 4)
        ]
        merged = merge_ux_artifacts(sub_artifacts)

        # Step 5: Validate merged artifact
        validate_merged_artifact(merged, "ux_spec")
        assert len(merged["flows"]) == 3
        assert len(merged["components"]) == 3
