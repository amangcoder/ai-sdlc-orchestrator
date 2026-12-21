"""Integration tests for the architecture fan-out phase.

Verifies:
- Specialist spawning: 3 when no mobile/AI scope, 4 when mobile, 5 when AI+mobile
- Correct ``arch/*`` namespace keys (no collisions)
- Seed-before-dispatch ordering (seed/architecture entries exist before agent calls)
- Schema-valid merged ``architecture.json`` via ``validate_merged_artifact``

All tests use mocked ``invoke_agent`` and claude-flow memory calls — no live LLM
invocations.  Covers AC-018 invariants for the architecture phase.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from orchestrator.fanout.architecture import (
    _build_agent_specs,
    run_architecture_fanout,
)
from orchestrator.fanout.coordinator import FanOutAgentSpec, FanOutCoordinator
from orchestrator.fanout.merge import merge_architecture_artifacts, validate_merged_artifact
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


# ── Helpers ──────────────────────────────────────────────────────────────────


def _pm_artifact(**overrides: Any) -> dict[str, Any]:
    """Minimal valid PM artifact dict."""
    base: dict[str, Any] = {
        "title": "Test Feature",
        "overview": "A test feature for integration testing.",
        "goals": ["Goal 1"],
        "requirements": [
            {"id": "REQ-001", "description": "Some requirement", "priority": "must-have"},
        ],
    }
    base.update(overrides)
    return base


def _make_config(
    speed_mode: SpeedMode = SpeedMode.STANDARD,
    max_concurrent: int = 5,
) -> MagicMock:
    """Create a mock OrchestratorConfig."""
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = max_concurrent
    config.knowledge_context = None
    config.knowledge = None
    config.workspace_root = "/tmp/test"
    config.claude_flow = MagicMock()
    config.claude_flow.enabled = False
    return config


def _make_arch_sub_artifact(specialist: str) -> dict[str, Any]:
    """Build a valid architecture sub-artifact for a given specialist."""
    return {
        "components": [
            {
                "name": f"{specialist}Component",
                "responsibility": f"Handles {specialist} concerns",
                "interfaces": [],
                "dependencies": [],
            }
        ],
        "data_flow": [
            {"from": f"{specialist}_src", "to": f"{specialist}_dst", "data": "data", "trigger": "request"}
        ],
        "tech_decisions": [
            {"decision": f"Use {specialist} pattern", "rationale": "Best fit"}
        ],
        "constraints": [f"{specialist} constraint"],
    }


def _make_execution_result(
    specialist: str, success: bool = True
) -> GraphExecutionResult:
    """Build a GraphExecutionResult with a valid sub-artifact."""
    return GraphExecutionResult(
        task_id=specialist,
        success=success,
        result=_make_arch_sub_artifact(specialist) if success else None,
        error=None if success else "Agent failed",
        duration_ms=100.0,
    )


# ── Specialist count tests ───────────────────────────────────────────────────


class TestSpecialistSpawningCount:
    """Verify 3/4/5 specialists based on scope detection in the PM artifact."""

    def test_3_specialists_when_no_mobile_no_ai(self) -> None:
        """Standard web feature → exactly 3 core specialists."""
        pm = _pm_artifact(overview="Standard web dashboard for admin users")
        specs = _build_agent_specs("Build a web dashboard", pm)
        assert len(specs) == 3
        ids = {s.agent_id for s in specs}
        assert ids == {
            "nextjs_architect",
            "database_architect_specialist",
            "nestjs_architect",
        }

    def test_4_specialists_when_mobile_detected(self) -> None:
        """Mobile scope → 3 core + Flutter = 4 specialists."""
        pm = _pm_artifact(overview="Build a Flutter mobile app for iOS and Android")
        specs = _build_agent_specs("Mobile app feature", pm)
        assert len(specs) == 4
        ids = {s.agent_id for s in specs}
        assert "flutter_architect" in ids

    def test_4_specialists_when_ai_detected(self) -> None:
        """AI scope (no mobile) → 3 core + LLM = 4 specialists."""
        pm = _pm_artifact(overview="Build an AI agent with LLM tool-use")
        specs = _build_agent_specs("AI agent feature", pm)
        assert len(specs) == 4
        ids = {s.agent_id for s in specs}
        assert "llm_agentic_architect" in ids
        assert "flutter_architect" not in ids

    def test_5_specialists_when_both_mobile_and_ai(self) -> None:
        """Both mobile + AI scope → 3 core + Flutter + LLM = 5 specialists."""
        pm = _pm_artifact(
            overview="Build a Flutter mobile app with AI agent and LLM integration"
        )
        specs = _build_agent_specs("Mobile AI feature", pm)
        assert len(specs) == 5
        ids = {s.agent_id for s in specs}
        assert "flutter_architect" in ids
        assert "llm_agentic_architect" in ids


# ── Namespace key tests ──────────────────────────────────────────────────────


class TestArchitectureNamespaceKeys:
    """Verify arch/* namespace keys are correct and collision-free."""

    def test_namespace_keys_use_arch_prefix(self) -> None:
        """All specialist namespace keys must start with 'arch/'."""
        pm = _pm_artifact(
            overview="Flutter mobile with AI agent LLM tool-use"
        )
        specs = _build_agent_specs("feature", pm)
        for spec in specs:
            assert spec.namespace_key.startswith("arch/"), (
                f"Expected 'arch/' prefix, got '{spec.namespace_key}'"
            )

    def test_no_namespace_key_collisions(self) -> None:
        """All 5 specialists must have unique namespace keys."""
        pm = _pm_artifact(
            overview="Flutter mobile with AI agent LLM tool-use"
        )
        specs = _build_agent_specs("feature", pm)
        keys = [s.namespace_key for s in specs]
        assert len(keys) == len(set(keys)), f"Duplicate namespace keys: {keys}"

    def test_expected_namespace_key_values(self) -> None:
        """Each specialist gets arch/<role_value> as namespace key."""
        pm = _pm_artifact(
            overview="Flutter mobile with AI agent LLM tool-use"
        )
        specs = _build_agent_specs("feature", pm)
        key_map = {s.agent_id: s.namespace_key for s in specs}
        assert key_map["nextjs_architect"] == "arch/nextjs_architect"
        assert key_map["database_architect_specialist"] == "arch/database_architect_specialist"
        assert key_map["nestjs_architect"] == "arch/nestjs_architect"
        assert key_map["flutter_architect"] == "arch/flutter_architect"
        assert key_map["llm_agentic_architect"] == "arch/llm_agentic_architect"


# ── Seed-before-dispatch ordering ────────────────────────────────────────────


class TestSeedBeforeDispatch:
    """Verify seed/architecture entries are written before agent dispatch."""

    @pytest.mark.asyncio
    async def test_seed_memory_called_before_dispatch(self) -> None:
        """The coordinator must call seed_memory before dispatch."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)
        call_order: list[str] = []

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord

            async def _track_seed(*args: Any, **kwargs: Any) -> None:
                call_order.append("seed_memory")

            async def _track_dispatch(*args: Any, **kwargs: Any) -> None:
                call_order.append("dispatch")
                return None  # turbo-like, just to return

            mock_coord.seed_memory.side_effect = _track_seed
            mock_coord.dispatch.side_effect = _track_dispatch

            await run_architecture_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build a dashboard",
                pm_artifact=_pm_artifact(),
            )

            assert call_order == ["seed_memory", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_contains_feature_request_and_pm_artifact(self) -> None:
        """Seed entries must include feature_request and pm_artifact."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            pm = _pm_artifact(title="Dashboard")
            await run_architecture_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build dashboard",
                pm_artifact=pm,
            )

            mock_coord.seed_memory.assert_awaited_once()
            seed_call = mock_coord.seed_memory.call_args
            upstream = seed_call.kwargs.get(
                "upstream_data", seed_call.args[0] if seed_call.args else {}
            )
            assert "feature_request" in upstream
            assert "pm_artifact" in upstream
            assert upstream["feature_request"] == "Build dashboard"

    @pytest.mark.asyncio
    async def test_seed_prefix_is_seed_architecture(self) -> None:
        """The coordinator's namespace manager should generate seed/architecture prefix."""
        from orchestrator.fanout.memory_namespace import MemoryNamespaceManager

        mgr = MemoryNamespaceManager(phase="architecture")
        assert mgr.seed_prefix() == "seed/architecture"


# ── Schema-valid merged artifact ─────────────────────────────────────────────


class TestMergedArtifactValidation:
    """Verify merged architecture artifact passes Pydantic validation."""

    def test_merged_artifact_validates(self) -> None:
        """Merging valid sub-artifacts should produce a schema-valid architecture dict."""
        sub_artifacts = [
            {
                **_make_arch_sub_artifact("nextjs_architect"),
                "_source_specialist": "nextjs_architect",
            },
            {
                **_make_arch_sub_artifact("database_architect_specialist"),
                "_source_specialist": "database_architect_specialist",
            },
            {
                **_make_arch_sub_artifact("nestjs_architect"),
                "_source_specialist": "nestjs_architect",
            },
        ]

        merged = merge_architecture_artifacts(sub_artifacts)

        # Should not raise
        validate_merged_artifact(merged, "architecture")

        # Structural checks
        assert len(merged["components"]) == 3
        assert len(merged["data_flow"]) == 3
        assert "merge_metadata" in merged
        assert "source_specialists" in merged["merge_metadata"]

    def test_merged_artifact_with_5_specialists(self) -> None:
        """Full 5-specialist merge should pass schema validation."""
        specialists = [
            "nextjs_architect",
            "database_architect_specialist",
            "nestjs_architect",
            "flutter_architect",
            "llm_agentic_architect",
        ]
        sub_artifacts = [
            {**_make_arch_sub_artifact(s), "_source_specialist": s}
            for s in specialists
        ]

        merged = merge_architecture_artifacts(sub_artifacts)
        validate_merged_artifact(merged, "architecture")
        assert len(merged["components"]) == 5
        assert set(merged["merge_metadata"]["source_specialists"]) == set(specialists)

    def test_merge_metadata_tracks_all_sources(self) -> None:
        """merge_metadata.source_specialists should list all contributing specialists."""
        sub_artifacts = [
            {
                **_make_arch_sub_artifact("nextjs_architect"),
                "_source_specialist": "nextjs_architect",
            },
            {
                **_make_arch_sub_artifact("database_architect_specialist"),
                "_source_specialist": "database_architect_specialist",
            },
        ]
        merged = merge_architecture_artifacts(sub_artifacts)
        specialists = merged["merge_metadata"]["source_specialists"]
        assert "nextjs_architect" in specialists
        assert "database_architect_specialist" in specialists


# ── End-to-end fan-out with mocked agent invocation ──────────────────────────


class TestEndToEndFanout:
    """End-to-end architecture fan-out with mocked invoke_agent."""

    @pytest.mark.asyncio
    async def test_standard_mode_dispatches_3_agents(self) -> None:
        """Standard mode with no mobile/AI scope dispatches 3 specialists."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = MagicMock(
                artifact={"components": [], "data_flow": [], "tech_decisions": []},
                telemetry=MagicMock(agent_count=3, wave_count=1, total_phase_duration_ms=100.0),
            )

            result = await run_architecture_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build a web app",
                pm_artifact=_pm_artifact(overview="Standard web application"),
            )

            # dispatch was called with exactly 3 agents
            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 3

    @pytest.mark.asyncio
    async def test_turbo_mode_returns_none(self) -> None:
        """Turbo mode skips fan-out entirely."""
        config = _make_config(speed_mode=SpeedMode.TURBO)

        result = await run_architecture_fanout(
            config=config,
            workspace=Path("/tmp/test"),
            feature_request="feature",
            pm_artifact=_pm_artifact(),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_mobile_scope_dispatches_4_agents(self) -> None:
        """Mobile scope in PM artifact adds Flutter specialist → 4 agents."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_architecture_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Mobile feature",
                pm_artifact=_pm_artifact(
                    overview="Build a Flutter mobile app"
                ),
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 4
            agent_ids = {a.agent_id for a in agents}
            assert "flutter_architect" in agent_ids

    @pytest.mark.asyncio
    async def test_ai_scope_dispatches_5_agents(self) -> None:
        """Both mobile + AI scope → 5 agents."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_architecture_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Mobile AI feature",
                pm_artifact=_pm_artifact(
                    overview="Flutter mobile app with AI agent LLM tool-use"
                ),
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 5

    @pytest.mark.asyncio
    async def test_all_agents_use_opus_model(self) -> None:
        """All architecture specialist agents must use the Opus model tier."""
        pm = _pm_artifact(
            overview="Flutter mobile app with AI agent LLM integration"
        )
        specs = _build_agent_specs("feature", pm)
        for spec in specs:
            assert spec.model == ModelTier.OPUS

    @pytest.mark.asyncio
    async def test_all_agents_have_no_dependencies(self) -> None:
        """Architecture specialists execute in a single wave — no inter-dependencies."""
        pm = _pm_artifact(
            overview="Flutter mobile app with AI agent LLM integration"
        )
        specs = _build_agent_specs("feature", pm)
        for spec in specs:
            assert spec.depends_on == []
