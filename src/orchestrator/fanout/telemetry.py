"""FanOut telemetry: structured recording of parallel agent execution metrics."""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any


@dataclass
class FanOutTelemetry:
    """Telemetry data for a fan-out phase execution.

    Records execution metrics for parallel agent coordination phases:
    - Number of agents spawned
    - Individual agent execution durations
    - Number of topological waves (batches) executed
    - Total wall-clock time from dispatch to merge completion
    - Time taken by the merge step

    All duration fields are in milliseconds for precision and consistency.
    """

    agent_count: int
    """Total number of agents spawned in this fan-out phase."""

    per_agent_duration_ms: dict[str, float]
    """Mapping of agent_id (str) to execution duration in milliseconds (float).

    Example: {"agent-001": 1234.5, "agent-002": 2345.6}
    """

    wave_count: int
    """Number of topological waves (execution batches) in the DAG."""

    total_phase_duration_ms: float
    """Wall-clock duration from dispatch to merge completion, in milliseconds.

    Includes: agent execution time + merge step time + coordination overhead.
    """

    merge_duration_ms: float
    """Duration of the merge step in milliseconds.

    This is the time to reconcile all per-agent outputs into a unified artifact.
    """

    def to_log_dict(self) -> dict[str, Any]:
        """Convert telemetry to a JSON-serializable dict for structlog logging.

        Returns a dict with snake_case keys that includes all 5 fields:
        - agent_count (int)
        - per_agent_duration_ms (dict[str, float])
        - wave_count (int)
        - total_phase_duration_ms (float)
        - merge_duration_ms (float)

        The dict is suitable for JSON serialization and retains full precision
        of all numeric values.

        Returns:
            A JSON-serializable dict with all telemetry fields.
        """
        return {
            "agent_count": self.agent_count,
            "per_agent_duration_ms": self.per_agent_duration_ms,
            "wave_count": self.wave_count,
            "total_phase_duration_ms": self.total_phase_duration_ms,
            "merge_duration_ms": self.merge_duration_ms,
        }

    def to_json_dict(self) -> dict[str, Any]:
        """Convert telemetry to a JSON-serializable dict (alias for to_log_dict).

        This is an alias for to_log_dict() to support explicit JSON serialization paths.

        Returns:
            A JSON-serializable dict with all telemetry fields.
        """
        return self.to_log_dict()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FanOutTelemetry:
        """Reconstruct FanOutTelemetry from a dict (e.g., from JSON deserialization).

        Validates that all required fields are present and have correct types.

        Args:
            data: A dict with keys matching FanOutTelemetry field names.

        Returns:
            A new FanOutTelemetry instance.

        Raises:
            KeyError: If a required field is missing.
            TypeError: If a field has an incorrect type.
        """
        required_fields = {
            "agent_count",
            "per_agent_duration_ms",
            "wave_count",
            "total_phase_duration_ms",
            "merge_duration_ms",
        }
        missing = required_fields - set(data.keys())
        if missing:
            raise KeyError(f"Missing required fields: {missing}")

        return cls(
            agent_count=int(data["agent_count"]),
            per_agent_duration_ms=dict(data["per_agent_duration_ms"]),
            wave_count=int(data["wave_count"]),
            total_phase_duration_ms=float(data["total_phase_duration_ms"]),
            merge_duration_ms=float(data["merge_duration_ms"]),
        )
