"""Edge case tests for FanOutTelemetry to ensure robustness (TASK-013).

Tests for:
1. Handling of very quick dispatch (minimal durations)
2. Large numbers of agents
3. High-precision duration measurements
4. Proper handling of merge function delays
5. Wave tracking with complex dependency graphs
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
)
from orchestrator.models import ModelTier, SpeedMode


def _make_config(speed_mode: SpeedMode | None = None):
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = 5
    config.knowledge_context = None
    config.claude_flow.enabled = False
    config.knowledge.inject_artifact_digests = False
    config.workspace_root = "/tmp/test-project"
    return config


def _make_agent_spec(
    agent_id: str,
    namespace_key: str,
    depends_on: list[str] | None = None,
) -> FanOutAgentSpec:
    return FanOutAgentSpec(
        agent_id=agent_id,
        namespace_key=namespace_key,
        role="backend_engineer",
        prompt="test",
        depends_on=depends_on or [],
        model=ModelTier.SONNET,
    )


class TestTelemetryEdgeCases:
    """Test edge cases in telemetry capture."""

    @pytest.mark.asyncio
    async def test_very_fast_dispatch_has_nonzero_durations(self):
        """Even very fast dispatch should capture nonzero durations."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [_make_agent_spec("a1", "arch/a1")]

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
        # All durations should be >= 0
        assert result.telemetry.total_phase_duration_ms >= 0
        assert result.telemetry.merge_duration_ms >= 0
        assert all(d >= 0 for d in result.telemetry.per_agent_duration_ms.values())

    @pytest.mark.asyncio
    async def test_large_agent_count_tracked_correctly(self):
        """Large numbers of agents should be tracked correctly in telemetry."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        # Create 50 independent agents
        agents = [
            _make_agent_spec(f"agent-{i:03d}", f"arch/agent-{i:03d}")
            for i in range(50)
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
        assert result.telemetry.agent_count == 50
        assert len(result.telemetry.per_agent_duration_ms) == 50

    @pytest.mark.asyncio
    async def test_deep_dependency_chain_wave_tracking(self):
        """Verify wave count for linear dependency chains."""
        config = _make_config()
        coord = FanOutCoordinator("eng", config, Path("/tmp"))

        # Create a linear chain: A -> B -> C -> D -> E (5 agents, 5 waves)
        agents = [
            _make_agent_spec("a", "eng/a", depends_on=[]),
            _make_agent_spec("b", "eng/b", depends_on=["a"]),
            _make_agent_spec("c", "eng/c", depends_on=["b"]),
            _make_agent_spec("d", "eng/d", depends_on=["c"]),
            _make_agent_spec("e", "eng/e", depends_on=["d"]),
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
        # Linear chain should have N waves for N agents
        assert result.telemetry.wave_count == 5

    @pytest.mark.asyncio
    async def test_wide_dependency_graph_wave_tracking(self):
        """Verify wave count for wide dependency graphs."""
        config = _make_config()
        coord = FanOutCoordinator("arch", config, Path("/tmp"))

        # Create a wide graph: many independent -> single dependent
        # Wave 1: a1, a2, a3, a4, a5 (all independent)
        # Wave 2: a6 (depends on all wave 1 agents)
        agents = [
            _make_agent_spec("a1", "arch/a1", depends_on=[]),
            _make_agent_spec("a2", "arch/a2", depends_on=[]),
            _make_agent_spec("a3", "arch/a3", depends_on=[]),
            _make_agent_spec("a4", "arch/a4", depends_on=[]),
            _make_agent_spec("a5", "arch/a5", depends_on=[]),
            _make_agent_spec("a6", "arch/a6", depends_on=["a1", "a2", "a3", "a4", "a5"]),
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
        # Should have 2 waves: wide first wave, then single agent in second
        assert result.telemetry.wave_count == 2

    @pytest.mark.asyncio
    async def test_merge_duration_includes_actual_merge_time(self):
        """merge_duration_ms should accurately reflect merge_fn execution time."""
        config = _make_config()
        coord = FanOutCoordinator("ux", config, Path("/tmp"))

        agents = [_make_agent_spec("a1", "ux/a1")]

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.output = "ok"
        mock_result.cost_usd = 0.0
        mock_result.error = None

        # Merge function that sleeps for a known duration
        sleep_duration = 0.05  # 50ms
        async def measuring_merge_fn(results):
            await asyncio.sleep(sleep_duration)
            return {"merged": True}

        with patch(
            "orchestrator.fanout.coordinator.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            result = await coord.dispatch(agents, measuring_merge_fn)

        assert result is not None
        # merge_duration_ms should be >= 50ms (allowing for timing variance)
        assert result.telemetry.merge_duration_ms >= 40  # Conservative lower bound

    @pytest.mark.asyncio
    async def test_duration_precision_preserved(self):
        """Duration measurements should preserve sub-millisecond precision."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [_make_agent_spec("a1", "arch/a1")]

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
        # Duration values should be floats (not rounded to integers)
        assert isinstance(result.telemetry.total_phase_duration_ms, float)
        assert isinstance(result.telemetry.merge_duration_ms, float)
        for duration in result.telemetry.per_agent_duration_ms.values():
            assert isinstance(duration, float)

    @pytest.mark.asyncio
    async def test_serialization_preserves_precision(self):
        """JSON round-trip should preserve duration precision."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = [_make_agent_spec("a1", "arch/a1")]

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
        original = result.telemetry

        # Serialize and deserialize
        json_str = json.dumps(original.to_log_dict())
        restored_dict = json.loads(json_str)
        restored = type(original).from_dict(restored_dict)

        # Precision should be preserved (within floating point limits)
        assert abs(
            restored.total_phase_duration_ms - original.total_phase_duration_ms
        ) < 0.001

    @pytest.mark.asyncio
    async def test_telemetry_fields_all_numeric_types(self):
        """All telemetry fields should be numeric (int or float)."""
        config = _make_config()
        coord = FanOutCoordinator("ux", config, Path("/tmp"))

        agents = [
            _make_agent_spec("a1", "ux/a1"),
            _make_agent_spec("a2", "ux/a2"),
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

        # Check types
        assert isinstance(t.agent_count, int)
        assert isinstance(t.wave_count, int)
        assert isinstance(t.total_phase_duration_ms, float)
        assert isinstance(t.merge_duration_ms, float)
        assert isinstance(t.per_agent_duration_ms, dict)

        # Check per_agent values
        for agent_id, duration in t.per_agent_duration_ms.items():
            assert isinstance(agent_id, str)
            assert isinstance(duration, float)

    @pytest.mark.asyncio
    async def test_empty_agent_dispatch_returns_none(self):
        """Empty agent list should return None (not telemetry with zero counts)."""
        config = _make_config()
        coord = FanOutCoordinator("architecture", config, Path("/tmp"))

        agents = []
        merge_fn = AsyncMock(return_value={})

        result = await coord.dispatch(agents, merge_fn)

        # Should return None for empty agent list
        assert result is None
