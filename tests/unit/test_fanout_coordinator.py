"""Unit tests for FanOutCoordinator — the generic phase coordinator for fan-out."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
    FanOutDispatchResult,
)
from orchestrator.fanout.memory_namespace import MemoryNamespaceManager
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.models import ModelTier, SpeedMode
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


def _make_agent_spec(
    agent_id: str = "agent-1",
    namespace_key: str = "ns/agent-1",
    role: str = "backend_engineer",
    prompt: str = "Do something",
    depends_on: list[str] | None = None,
    model: ModelTier = ModelTier.SONNET,
) -> FanOutAgentSpec:
    return FanOutAgentSpec(
        agent_id=agent_id,
        namespace_key=namespace_key,
        role=role,
        prompt=prompt,
        depends_on=depends_on or [],
        model=model,
    )


# ── FanOutAgentSpec tests ────────────────────────────────────────────────────


class TestFanOutAgentSpec:
    """Tests for the FanOutAgentSpec dataclass."""

    def test_create_minimal(self):
        spec = FanOutAgentSpec(
            agent_id="a1",
            namespace_key="ns/a1",
            role="backend_engineer",
            prompt="test",
        )
        assert spec.agent_id == "a1"
        assert spec.namespace_key == "ns/a1"
        assert spec.depends_on == []
        assert spec.model == ModelTier.SONNET

    def test_create_with_depends(self):
        spec = FanOutAgentSpec(
            agent_id="a2",
            namespace_key="ns/a2",
            role="frontend_engineer",
            prompt="test",
            depends_on=["a1"],
            model=ModelTier.OPUS,
        )
        assert spec.depends_on == ["a1"]
        assert spec.model == ModelTier.OPUS

    def test_frozen(self):
        spec = _make_agent_spec()
        with pytest.raises(AttributeError):
            spec.agent_id = "new-id"  # type: ignore[misc]


# ── FanOutCoordinator.__init__ tests ─────────────────────────────────────────


class TestFanOutCoordinatorInit:
    """Tests for FanOutCoordinator initialization."""

    def test_init_stores_fields(self):
        config = _make_config()
        workspace = Path("/tmp/ws")
        coord = FanOutCoordinator("architecture", config, workspace)
        assert coord.phase_name == "architecture"
        assert coord.config is config
        assert coord.workspace == workspace
        assert coord.run_logger is None

    def test_init_with_run_logger(self):
        config = _make_config()
        logger = MagicMock()
        coord = FanOutCoordinator("ux", config, Path("/tmp"), run_logger=logger)
        assert coord.run_logger is logger

    def test_init_creates_namespace_manager(self):
        config = _make_config()
        coord = FanOutCoordinator("task_breakdown", config, Path("/tmp"))
        assert isinstance(coord._namespace_mgr, MemoryNamespaceManager)
        assert coord._namespace_mgr.phase == "task_breakdown"


# ── seed_memory tests ────────────────────────────────────────────────────────


class TestSeedMemory:
    """Tests for FanOutCoordinator.seed_memory."""

    @pytest.mark.asyncio
    async def test_seed_memory_uses_default_prefix(self):
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator(
            "architecture", config, Path("/tmp"), run_logger=run_logger
        )

        await coord.seed_memory({"prd": "some-prd-data", "reqs": "req-list"})

        # Should log 2 events with the default prefix seed/architecture
        calls = run_logger.log_event.call_args_list
        assert len(calls) == 2
        keys = {c[0][1]["key"] for c in calls}
        assert "seed/architecture/prd" in keys
        assert "seed/architecture/reqs" in keys

    @pytest.mark.asyncio
    async def test_seed_memory_custom_prefix(self):
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator(
            "ux", config, Path("/tmp"), run_logger=run_logger
        )

        await coord.seed_memory({"data": "value"}, prefix="custom/prefix")

        call_args = run_logger.log_event.call_args_list[0]
        assert call_args[0][1]["key"] == "custom/prefix/data"

    @pytest.mark.asyncio
    async def test_seed_memory_serializes_non_string_values(self):
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator(
            "task_breakdown", config, Path("/tmp"), run_logger=run_logger
        )

        await coord.seed_memory({"tasks": [{"id": "T1"}, {"id": "T2"}]})

        # The content_length should reflect JSON serialization
        call_args = run_logger.log_event.call_args_list[0]
        assert call_args[0][1]["content_length"] > 0

    @pytest.mark.asyncio
    async def test_seed_memory_no_run_logger(self):
        """seed_memory should not crash when run_logger is None."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        # Should not raise
        await coord.seed_memory({"key": "value"})


# ── dispatch: speed mode tests ───────────────────────────────────────────────


class TestDispatchSpeedMode:
    """Tests for speed-mode branching in dispatch."""

    @pytest.mark.asyncio
    async def test_turbo_returns_none(self):
        config = _make_config(speed_mode=SpeedMode.TURBO)
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        agents = [_make_agent_spec()]
        merge_fn = AsyncMock(return_value={})

        result = await coord.dispatch(agents, merge_fn)

        assert result is None
        merge_fn.assert_not_called()

    @pytest.mark.asyncio
    async def test_standard_dispatches_normally(self):
        """Standard mode should not return None (i.e., should dispatch)."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        agents = [_make_agent_spec()]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "done"
        mock_result.cost_usd = 0.01
        mock_result.turns_used = 5
        mock_result.input_tokens = 100
        mock_result.output_tokens = 50
        mock_result.error = None

        merge_fn = AsyncMock(return_value={"merged": True})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None
        assert result.artifact == {"merged": True}

    @pytest.mark.asyncio
    async def test_none_speed_mode_dispatches(self):
        """When speed_mode is None (unset), should dispatch normally."""
        config = _make_config(speed_mode=None)
        coord = FanOutCoordinator("ux", config, Path("/tmp"))
        agents = [_make_agent_spec()]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "done"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        merge_fn = AsyncMock(return_value={})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None


# ── dispatch: namespace uniqueness tests ─────────────────────────────────────


class TestDispatchNamespaceUniqueness:
    """Tests that dispatch raises ValueError on duplicate namespace keys."""

    @pytest.mark.asyncio
    async def test_duplicate_namespace_raises(self):
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/frontend"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/frontend"),
        ]
        merge_fn = AsyncMock()

        with pytest.raises(ValueError, match="already registered"):
            await coord.dispatch(agents, merge_fn)

    @pytest.mark.asyncio
    async def test_unique_namespaces_pass(self):
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/frontend"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/backend"),
        ]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "ok"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        merge_fn = AsyncMock(return_value={})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None


# ── dispatch: DAG execution tests ───────────────────────────────────────────


class TestDispatchDAGExecution:
    """Tests that dispatch builds and executes a DAG correctly."""

    @pytest.mark.asyncio
    async def test_single_agent(self):
        config = _make_config()
        coord = FanOutCoordinator("ux", config, Path("/tmp"))

        agents = [_make_agent_spec(agent_id="a1", namespace_key="ux/req-001")]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "sub-artifact"
        mock_result.cost_usd = 0.01
        mock_result.error = None

        merge_fn = AsyncMock(return_value={"ux": "merged"})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None
        assert result.artifact == {"ux": "merged"}
        merge_fn.assert_called_once()

    @pytest.mark.asyncio
    async def test_linear_chain(self):
        """A→B: B depends on A, should execute in 2 waves."""
        config = _make_config()
        coord = FanOutCoordinator("eng", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a", namespace_key="eng/a"),
            _make_agent_spec(
                agent_id="b", namespace_key="eng/b", depends_on=["a"]
            ),
        ]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "ok"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        merge_fn = AsyncMock(return_value={})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None
        assert result.telemetry.wave_count == 2
        assert result.telemetry.agent_count == 2

    @pytest.mark.asyncio
    async def test_diamond_dag(self):
        """Diamond: A→(B,C)→D. Should execute in 3 waves."""
        config = _make_config()
        coord = FanOutCoordinator("arch", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a", namespace_key="arch/a"),
            _make_agent_spec(
                agent_id="b", namespace_key="arch/b", depends_on=["a"]
            ),
            _make_agent_spec(
                agent_id="c", namespace_key="arch/c", depends_on=["a"]
            ),
            _make_agent_spec(
                agent_id="d",
                namespace_key="arch/d",
                depends_on=["b", "c"],
            ),
        ]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "done"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        merge_fn = AsyncMock(return_value={"diamond": True})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None
        assert result.telemetry.wave_count == 3
        assert result.telemetry.agent_count == 4


# ── dispatch: telemetry tests ───────────────────────────────────────────────


class TestDispatchTelemetry:
    """Tests that dispatch records correct telemetry."""

    @pytest.mark.asyncio
    async def test_telemetry_fields(self):
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator(
            "architecture", config, Path("/tmp"), run_logger=run_logger
        )

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/frontend"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/backend"),
        ]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "ok"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        merge_fn = AsyncMock(return_value={})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, merge_fn)

        assert result is not None
        t = result.telemetry
        assert isinstance(t, FanOutTelemetry)
        assert t.agent_count == 2
        assert "a1" in t.per_agent_duration_ms
        assert "a2" in t.per_agent_duration_ms
        assert t.wave_count >= 1
        assert t.total_phase_duration_ms > 0
        assert t.merge_duration_ms >= 0

    @pytest.mark.asyncio
    async def test_telemetry_logged_to_run_logger(self):
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator(
            "ux", config, Path("/tmp"), run_logger=run_logger
        )

        agents = [_make_agent_spec(agent_id="a1", namespace_key="ux/r1")]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "ok"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        merge_fn = AsyncMock(return_value={})

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            await coord.dispatch(agents, merge_fn)

        # Check that fanout_phase_complete was logged
        event_names = [c[0][0] for c in run_logger.log_event.call_args_list]
        assert "fanout_phase_complete" in event_names


# ── dispatch: merge_fn tests ────────────────────────────────────────────────


class TestDispatchMerge:
    """Tests that merge_fn is called correctly after all agents complete."""

    @pytest.mark.asyncio
    async def test_merge_fn_receives_results(self):
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/fe"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/be"),
        ]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "sub-output"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        captured_results: list[Any] = []

        async def _merge(results: list[GraphExecutionResult]) -> dict:
            captured_results.extend(results)
            return {"merged": True}

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, _merge)

        assert result is not None
        assert result.artifact == {"merged": True}
        assert len(captured_results) == 2
        assert all(isinstance(r, GraphExecutionResult) for r in captured_results)

    @pytest.mark.asyncio
    async def test_merge_fn_not_called_on_turbo(self):
        config = _make_config(speed_mode=SpeedMode.TURBO)
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        merge_fn = AsyncMock()

        result = await coord.dispatch([_make_agent_spec()], merge_fn)

        assert result is None
        merge_fn.assert_not_called()


# ── dispatch: empty agents ───────────────────────────────────────────────────


class TestDispatchEmpty:
    """Tests for dispatch with empty agent list."""

    @pytest.mark.asyncio
    async def test_empty_agents_returns_none(self):
        config = _make_config()
        coord = FanOutCoordinator("ux", config, Path("/tmp"))
        merge_fn = AsyncMock()

        result = await coord.dispatch([], merge_fn)

        assert result is None
        merge_fn.assert_not_called()


# ── _build_agent_prompt tests ────────────────────────────────────────────────


class TestBuildAgentPrompt:
    """Tests for prompt construction with injected context."""

    def test_prompt_contains_spec_prompt(self):
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        spec = _make_agent_spec(prompt="Build the frontend")

        prompt = coord._build_agent_prompt(spec)

        assert "Build the frontend" in prompt

    def test_prompt_contains_namespace_instructions(self):
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        spec = _make_agent_spec(
            agent_id="fe-agent", namespace_key="arch/frontend"
        )

        prompt = coord._build_agent_prompt(spec)

        assert "arch/frontend" in prompt
        assert "fe-agent" in prompt
        assert "architecture" in prompt
        assert "memory_store" in prompt

    def test_prompt_includes_knowledge_context_when_available(self):
        config = _make_config()
        kc = MagicMock()
        kc.brief = "Test brief"
        kc.mcp_configured = True
        config.knowledge_context = kc

        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        spec = _make_agent_spec()

        with patch(
            "orchestrator.phases._inject_knowledge_context",
            return_value="## Knowledge Context\nSome knowledge here",
        ):
            prompt = coord._build_agent_prompt(spec)

        assert "Knowledge Context" in prompt


# ── _build_mcp_servers tests ────────────────────────────────────────────────


class TestBuildMcpServers:
    """Tests that MCP server config includes ai-code-knowledge tools."""

    def test_returns_none_when_no_mcp_configured(self):
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        spec = _make_agent_spec()

        result = coord._build_mcp_servers(spec)

        assert result is None

    def test_includes_knowledge_mcp_when_configured(self):
        config = _make_config()
        kc = MagicMock()
        kc.mcp_configured = True
        config.knowledge_context = kc
        config.knowledge.aicoder_path = "/path/to/aicoder"

        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        spec = _make_agent_spec()

        knowledge_config = {"ai-code-knowledge": {"type": "stdio", "command": "node"}}

        with patch(
            "orchestrator.knowledge.get_mcp_server_config",
            return_value=knowledge_config,
        ):
            result = coord._build_mcp_servers(spec)

        assert result is not None
        assert "ai-code-knowledge" in result

    def test_includes_claude_flow_when_enabled(self):
        config = _make_config()
        config.claude_flow.enabled = True

        coord = FanOutCoordinator("architecture", config, Path("/tmp"))
        spec = _make_agent_spec()

        cf_config = {"claude-flow": {"type": "stdio", "command": "npx"}}

        with patch(
            "orchestrator.claude_flow_bridge.get_claude_flow_mcp_config",
            return_value=cf_config,
        ):
            result = coord._build_mcp_servers(spec)

        assert result is not None
        assert "claude-flow" in result


# ── _agent_name_for_role tests ───────────────────────────────────────────────


class TestAgentNameForRole:
    """Tests for role → agent name mapping."""

    def test_maps_role_directly(self):
        assert FanOutCoordinator._agent_name_for_role("backend_engineer") == "backend_engineer"
        assert FanOutCoordinator._agent_name_for_role("nextjs_architect") == "nextjs_architect"


# ── FanOutDispatchResult tests ───────────────────────────────────────────────


class TestFanOutDispatchResult:
    """Tests for the dispatch result dataclass."""

    def test_stores_all_fields(self):
        telemetry = FanOutTelemetry(
            agent_count=2,
            per_agent_duration_ms={"a1": 100.0, "a2": 200.0},
            wave_count=1,
            total_phase_duration_ms=500.0,
            merge_duration_ms=50.0,
        )
        results = [
            GraphExecutionResult(task_id="a1", success=True, duration_ms=100.0),
            GraphExecutionResult(task_id="a2", success=True, duration_ms=200.0),
        ]
        dispatch_result = FanOutDispatchResult(
            artifact={"merged": True},
            telemetry=telemetry,
            results=results,
        )

        assert dispatch_result.artifact == {"merged": True}
        assert dispatch_result.telemetry.agent_count == 2
        assert len(dispatch_result.results) == 2


# ── Agent failure propagation ───────────────────────────────────────────────


class TestDispatchAgentFailure:
    """Tests that agent failures are propagated correctly."""

    @pytest.mark.asyncio
    async def test_failed_agent_raises_in_execute_fn(self):
        """When invoke_agent returns failure, _invoke_agent raises RuntimeError."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        mock_result = MagicMock()
        mock_result.success = False
        mock_result.error = "Agent crashed"

        spec = _make_agent_spec()

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            with pytest.raises(RuntimeError, match="Agent crashed"):
                await coord._invoke_agent(spec)
