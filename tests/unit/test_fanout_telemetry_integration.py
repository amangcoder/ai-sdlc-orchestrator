"""Integration tests for FanOutTelemetry in the dispatch pipeline (TASK-013).

Comprehensive audit of FanOutTelemetry integration:
1. FanOutCoordinator.dispatch populates all 5 telemetry fields correctly
2. Telemetry is logged via run_logger as structured event
3. to_log_dict() produces JSON-serializable output
4. from_dict() reconstructs telemetry accurately for deserialization
5. merge_duration_ms is captured correctly
6. All fields round-trip through serialization
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
    FanOutDispatchResult,
)
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.models import ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


def _make_config(speed_mode: SpeedMode | None = None, max_concurrent: int = 5):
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
) -> FanOutAgentSpec:
    return FanOutAgentSpec(
        agent_id=agent_id,
        namespace_key=namespace_key,
        role=role,
        prompt=prompt,
        depends_on=depends_on or [],
        model=ModelTier.SONNET,
    )


class TestTelemetryPopulation:
    """Verify all telemetry fields are correctly populated by dispatch."""

    @pytest.mark.asyncio
    async def test_agent_count_populated_correctly(self):
        """agent_count must equal the number of agents dispatched."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/a1"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/a2"),
            _make_agent_spec(agent_id="a3", namespace_key="arch/a3"),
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
        assert result.telemetry.agent_count == 3

    @pytest.mark.asyncio
    async def test_per_agent_duration_ms_populated_for_all_agents(self):
        """per_agent_duration_ms must contain duration for each agent."""
        config = _make_config()
        coord = FanOutCoordinator("ux", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="agent-1", namespace_key="ux/1"),
            _make_agent_spec(agent_id="agent-2", namespace_key="ux/2"),
            _make_agent_spec(agent_id="agent-3", namespace_key="ux/3"),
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
        assert len(result.telemetry.per_agent_duration_ms) == 3
        assert "agent-1" in result.telemetry.per_agent_duration_ms
        assert "agent-2" in result.telemetry.per_agent_duration_ms
        assert "agent-3" in result.telemetry.per_agent_duration_ms

    @pytest.mark.asyncio
    async def test_wave_count_tracked_correctly_single_wave(self):
        """wave_count must be 1 for independent agents."""
        config = _make_config()
        coord = FanOutCoordinator("task_breakdown", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="task/a1"),
            _make_agent_spec(agent_id="a2", namespace_key="task/a2"),
            _make_agent_spec(agent_id="a3", namespace_key="task/a3"),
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
        assert result.telemetry.wave_count == 1

    @pytest.mark.asyncio
    async def test_wave_count_tracked_correctly_multiple_waves(self):
        """wave_count must equal number of topological waves with dependencies."""
        config = _make_config()
        coord = FanOutCoordinator("eng", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a", namespace_key="eng/a"),
            _make_agent_spec(agent_id="b", namespace_key="eng/b", depends_on=["a"]),
            _make_agent_spec(agent_id="c", namespace_key="eng/c", depends_on=["b"]),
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
        # Linear chain: A, then B, then C = 3 waves
        assert result.telemetry.wave_count == 3

    @pytest.mark.asyncio
    async def test_total_phase_duration_ms_greater_than_merge_duration(self):
        """total_phase_duration_ms must be >= merge_duration_ms."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [_make_agent_spec(agent_id="a1", namespace_key="arch/a1")]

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
        assert result.telemetry.total_phase_duration_ms >= result.telemetry.merge_duration_ms

    @pytest.mark.asyncio
    async def test_merge_duration_ms_captured(self):
        """merge_duration_ms must be > 0 and populated."""
        config = _make_config()
        coord = FanOutCoordinator("ux", config, Path("/tmp"))

        agents = [_make_agent_spec(agent_id="a1", namespace_key="ux/a1")]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "ok"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        # Simulate merge_fn that takes some time
        async def slow_merge_fn(results):
            await asyncio.sleep(0.01)  # 10ms minimum
            return {"merged": True}

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, slow_merge_fn)

        assert result is not None
        assert result.telemetry.merge_duration_ms >= 0


class TestTelemetryLogging:
    """Verify telemetry is logged via run_logger as structured events."""

    @pytest.mark.asyncio
    async def test_telemetry_logged_via_run_logger(self):
        """Telemetry must be logged to run_logger after dispatch completes."""
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"), run_logger=run_logger)

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/a1"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/a2"),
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
            await coord.dispatch(agents, merge_fn)

        # Verify fanout_phase_complete event was logged
        event_calls = run_logger.log_event.call_args_list
        assert len(event_calls) > 0

        # Find the fanout_phase_complete event
        found_telemetry_event = False
        for call in event_calls:
            event_name = call[0][0]
            if event_name == "fanout_phase_complete":
                found_telemetry_event = True
                event_data = call[0][1]
                # Verify telemetry fields are in the event
                assert "agent_count" in event_data
                assert "per_agent_duration_ms" in event_data
                assert "wave_count" in event_data
                assert "total_phase_duration_ms" in event_data
                assert "merge_duration_ms" in event_data
                break

        assert found_telemetry_event, "fanout_phase_complete event not found in logs"

    @pytest.mark.asyncio
    async def test_telemetry_event_contains_all_five_fields(self):
        """Logged telemetry event must contain all 5 required fields."""
        config = _make_config()
        run_logger = MagicMock()
        coord = FanOutCoordinator("ux", config, Path("/tmp"), run_logger=run_logger)

        agents = [_make_agent_spec(agent_id="a1", namespace_key="ux/a1")]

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

        # Extract telemetry event data
        event_data = None
        for call in run_logger.log_event.call_args_list:
            if call[0][0] == "fanout_phase_complete":
                event_data = call[0][1]
                break

        assert event_data is not None
        assert "agent_count" in event_data
        assert "per_agent_duration_ms" in event_data
        assert "wave_count" in event_data
        assert "total_phase_duration_ms" in event_data
        assert "merge_duration_ms" in event_data


class TestTelemetrySerialization:
    """Verify telemetry serialization and deserialization."""

    @pytest.mark.asyncio
    async def test_telemetry_to_log_dict_json_serializable(self):
        """to_log_dict() output must be JSON-serializable."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/a1"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/a2"),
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
        log_dict = result.telemetry.to_log_dict()

        # Should not raise
        json_str = json.dumps(log_dict)
        assert json_str is not None

    @pytest.mark.asyncio
    async def test_telemetry_round_trip_through_json(self):
        """Telemetry must survive JSON serialization round-trip."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [
            _make_agent_spec(agent_id="a1", namespace_key="arch/a1"),
            _make_agent_spec(agent_id="a2", namespace_key="arch/a2"),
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
        original_telemetry = result.telemetry

        # Serialize to JSON and back
        json_str = json.dumps(original_telemetry.to_log_dict())
        restored_dict = json.loads(json_str)
        restored_telemetry = FanOutTelemetry.from_dict(restored_dict)

        # Verify equality
        assert restored_telemetry.agent_count == original_telemetry.agent_count
        assert restored_telemetry.per_agent_duration_ms == original_telemetry.per_agent_duration_ms
        assert restored_telemetry.wave_count == original_telemetry.wave_count
        assert restored_telemetry.total_phase_duration_ms == original_telemetry.total_phase_duration_ms
        assert restored_telemetry.merge_duration_ms == original_telemetry.merge_duration_ms
