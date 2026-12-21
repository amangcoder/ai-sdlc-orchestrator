"""Unit tests for FanOutTelemetry dataclass."""

from __future__ import annotations

import json
from dataclasses import fields
from typing import get_type_hints

import pytest

from orchestrator.fanout.telemetry import FanOutTelemetry


class TestFanOutTelemetryDataclass:
    """Tests for FanOutTelemetry dataclass structure and fields."""

    def test_has_exactly_five_fields(self):
        """FanOutTelemetry must have exactly 5 fields."""
        field_names = {f.name for f in fields(FanOutTelemetry)}
        expected = {
            "agent_count",
            "per_agent_duration_ms",
            "wave_count",
            "total_phase_duration_ms",
            "merge_duration_ms",
        }
        assert field_names == expected, f"Expected {expected}, got {field_names}"

    def test_field_types(self):
        """Verify field type annotations."""
        hints = get_type_hints(FanOutTelemetry)
        assert hints["agent_count"] is int
        assert hints["per_agent_duration_ms"] == dict[str, float]
        assert hints["wave_count"] is int
        assert hints["total_phase_duration_ms"] is float
        assert hints["merge_duration_ms"] is float

    def test_instantiate_with_minimal_values(self):
        """Create a FanOutTelemetry instance with minimal values."""
        telemetry = FanOutTelemetry(
            agent_count=0,
            per_agent_duration_ms={},
            wave_count=0,
            total_phase_duration_ms=0.0,
            merge_duration_ms=0.0,
        )
        assert telemetry.agent_count == 0
        assert telemetry.per_agent_duration_ms == {}
        assert telemetry.wave_count == 0
        assert telemetry.total_phase_duration_ms == 0.0
        assert telemetry.merge_duration_ms == 0.0

    def test_instantiate_with_realistic_values(self):
        """Create a FanOutTelemetry instance with realistic values."""
        per_agent = {"agent-001": 1234.5, "agent-002": 2345.6, "agent-003": 1111.1}
        telemetry = FanOutTelemetry(
            agent_count=3,
            per_agent_duration_ms=per_agent,
            wave_count=2,
            total_phase_duration_ms=5000.0,
            merge_duration_ms=500.0,
        )
        assert telemetry.agent_count == 3
        assert telemetry.per_agent_duration_ms == per_agent
        assert telemetry.wave_count == 2
        assert telemetry.total_phase_duration_ms == 5000.0
        assert telemetry.merge_duration_ms == 500.0

    def test_per_agent_duration_ms_accepts_string_keys_and_float_values(self):
        """per_agent_duration_ms should accept arbitrary agent_id strings as keys."""
        per_agent = {
            "task-1": 100.0,
            "task-2": 200.5,
            "architecture-specialist-db": 1500.75,
        }
        telemetry = FanOutTelemetry(
            agent_count=3,
            per_agent_duration_ms=per_agent,
            wave_count=1,
            total_phase_duration_ms=2000.0,
            merge_duration_ms=100.0,
        )
        assert telemetry.per_agent_duration_ms == per_agent


class TestFanOutTelemetryToLogDict:
    """Tests for FanOutTelemetry.to_log_dict() method."""

    def test_to_log_dict_returns_dict(self):
        """to_log_dict() must return a dict."""
        telemetry = FanOutTelemetry(
            agent_count=1,
            per_agent_duration_ms={"agent-1": 100.0},
            wave_count=1,
            total_phase_duration_ms=100.0,
            merge_duration_ms=10.0,
        )
        result = telemetry.to_log_dict()
        assert isinstance(result, dict)

    def test_to_log_dict_includes_all_fields(self):
        """to_log_dict() must include all 5 fields."""
        per_agent = {"agent-1": 100.0, "agent-2": 200.0}
        telemetry = FanOutTelemetry(
            agent_count=2,
            per_agent_duration_ms=per_agent,
            wave_count=1,
            total_phase_duration_ms=300.0,
            merge_duration_ms=50.0,
        )
        result = telemetry.to_log_dict()
        assert set(result.keys()) == {
            "agent_count",
            "per_agent_duration_ms",
            "wave_count",
            "total_phase_duration_ms",
            "merge_duration_ms",
        }

    def test_to_log_dict_snake_case_keys(self):
        """to_log_dict() must use snake_case keys."""
        telemetry = FanOutTelemetry(
            agent_count=1,
            per_agent_duration_ms={},
            wave_count=1,
            total_phase_duration_ms=100.0,
            merge_duration_ms=10.0,
        )
        result = telemetry.to_log_dict()
        # All keys should be snake_case (no camelCase, no spaces)
        for key in result.keys():
            assert key == key.lower()
            assert "_" in key or key.isalnum()

    def test_to_log_dict_preserves_values_exactly(self):
        """to_log_dict() must preserve all values without modification."""
        per_agent = {
            "agent-1": 1234.567,
            "agent-2": 9999.999,
            "agent-3": 0.001,
        }
        telemetry = FanOutTelemetry(
            agent_count=3,
            per_agent_duration_ms=per_agent,
            wave_count=5,
            total_phase_duration_ms=12000.123456,
            merge_duration_ms=500.789,
        )
        result = telemetry.to_log_dict()
        assert result["agent_count"] == 3
        assert result["per_agent_duration_ms"] == per_agent
        assert result["wave_count"] == 5
        assert result["total_phase_duration_ms"] == 12000.123456
        assert result["merge_duration_ms"] == 500.789

    def test_to_log_dict_json_serializable(self):
        """to_log_dict() output must be JSON-serializable."""
        per_agent = {"agent-1": 100.5, "agent-2": 200.75}
        telemetry = FanOutTelemetry(
            agent_count=2,
            per_agent_duration_ms=per_agent,
            wave_count=2,
            total_phase_duration_ms=301.25,
            merge_duration_ms=50.5,
        )
        log_dict = telemetry.to_log_dict()
        # Should not raise an exception
        json_str = json.dumps(log_dict)
        assert json_str is not None
        # Verify round-trip
        parsed = json.loads(json_str)
        assert parsed["agent_count"] == 2
        assert parsed["per_agent_duration_ms"] == per_agent
        assert parsed["wave_count"] == 2
        assert parsed["total_phase_duration_ms"] == 301.25
        assert parsed["merge_duration_ms"] == 50.5

    def test_to_log_dict_no_loss_of_precision(self):
        """to_log_dict() must not lose precision in float values."""
        # Test with high-precision floats
        high_precision_values = {
            "agent-1": 1234.56789012345,
            "agent-2": 9876.54321098765,
        }
        telemetry = FanOutTelemetry(
            agent_count=2,
            per_agent_duration_ms=high_precision_values,
            wave_count=1,
            total_phase_duration_ms=11111.1111111,
            merge_duration_ms=222.222222,
        )
        result = telemetry.to_log_dict()
        # Precision should be maintained (Python floats preserve precision)
        assert result["per_agent_duration_ms"]["agent-1"] == 1234.56789012345
        assert result["per_agent_duration_ms"]["agent-2"] == 9876.54321098765
        assert result["total_phase_duration_ms"] == 11111.1111111
        assert result["merge_duration_ms"] == 222.222222


class TestFanOutTelemetryToJsonDict:
    """Tests for FanOutTelemetry.to_json_dict() method."""

    def test_to_json_dict_returns_dict(self):
        """to_json_dict() must return a dict."""
        telemetry = FanOutTelemetry(
            agent_count=1,
            per_agent_duration_ms={"agent-1": 100.0},
            wave_count=1,
            total_phase_duration_ms=100.0,
            merge_duration_ms=10.0,
        )
        result = telemetry.to_json_dict()
        assert isinstance(result, dict)

    def test_to_json_dict_equals_to_log_dict(self):
        """to_json_dict() should return the same as to_log_dict()."""
        telemetry = FanOutTelemetry(
            agent_count=2,
            per_agent_duration_ms={"agent-1": 100.0, "agent-2": 200.0},
            wave_count=2,
            total_phase_duration_ms=300.0,
            merge_duration_ms=50.0,
        )
        assert telemetry.to_json_dict() == telemetry.to_log_dict()


class TestFanOutTelemetryJsonSerializationDeserialization:
    """Tests for JSON round-trip serialization and deserialization."""

    def test_json_round_trip_minimal(self):
        """Minimal telemetry must survive JSON round-trip."""
        original = FanOutTelemetry(
            agent_count=0,
            per_agent_duration_ms={},
            wave_count=0,
            total_phase_duration_ms=0.0,
            merge_duration_ms=0.0,
        )
        json_str = json.dumps(original.to_log_dict())
        parsed = json.loads(json_str)
        restored = FanOutTelemetry.from_dict(parsed)
        assert restored == original

    def test_json_round_trip_realistic(self):
        """Realistic telemetry must survive JSON round-trip."""
        original = FanOutTelemetry(
            agent_count=5,
            per_agent_duration_ms={
                "task-1": 1000.5,
                "task-2": 2000.75,
                "task-3": 1500.25,
                "task-4": 3000.1,
                "task-5": 500.999,
            },
            wave_count=3,
            total_phase_duration_ms=8500.5,
            merge_duration_ms=250.25,
        )
        json_str = json.dumps(original.to_log_dict())
        parsed = json.loads(json_str)
        restored = FanOutTelemetry.from_dict(parsed)
        assert restored == original
        assert restored.agent_count == 5
        assert len(restored.per_agent_duration_ms) == 5
        assert restored.wave_count == 3
        assert restored.total_phase_duration_ms == 8500.5
        assert restored.merge_duration_ms == 250.25

    def test_json_round_trip_high_precision(self):
        """High-precision floats must survive JSON round-trip."""
        original = FanOutTelemetry(
            agent_count=2,
            per_agent_duration_ms={
                "agent-1": 1234.56789012345,
                "agent-2": 9876.54321098765,
            },
            wave_count=1,
            total_phase_duration_ms=11111.1111111111,
            merge_duration_ms=222.222222222,
        )
        json_str = json.dumps(original.to_log_dict())
        parsed = json.loads(json_str)
        restored = FanOutTelemetry.from_dict(parsed)
        # JSON should preserve precision
        assert restored.per_agent_duration_ms["agent-1"] == 1234.56789012345
        assert restored.merge_duration_ms == 222.222222222

    def test_from_dict_with_extra_fields_ignored(self):
        """from_dict() should ignore extra fields not in FanOutTelemetry."""
        data = {
            "agent_count": 2,
            "per_agent_duration_ms": {"agent-1": 100.0},
            "wave_count": 1,
            "total_phase_duration_ms": 100.0,
            "merge_duration_ms": 10.0,
            "extra_field": "should be ignored",
            "another_extra": 999,
        }
        telemetry = FanOutTelemetry.from_dict(data)
        assert telemetry.agent_count == 2
        assert telemetry.wave_count == 1

    def test_from_dict_missing_field_raises_error(self):
        """from_dict() should raise KeyError if required field is missing."""
        incomplete_data = {
            "agent_count": 2,
            "per_agent_duration_ms": {"agent-1": 100.0},
            "wave_count": 1,
            # missing: total_phase_duration_ms
            # missing: merge_duration_ms
        }
        with pytest.raises(KeyError):
            FanOutTelemetry.from_dict(incomplete_data)

    def test_from_dict_type_coercion(self):
        """from_dict() should coerce compatible types."""
        data = {
            "agent_count": 2,  # int
            "per_agent_duration_ms": {"agent-1": 100.0},
            "wave_count": 1,  # int
            "total_phase_duration_ms": 100,  # int -> should coerce to float
            "merge_duration_ms": 10.0,
        }
        telemetry = FanOutTelemetry.from_dict(data)
        assert isinstance(telemetry.total_phase_duration_ms, float)
        assert telemetry.total_phase_duration_ms == 100.0


class TestFanOutTelemetryEdgeCases:
    """Tests for edge cases and boundary conditions."""

    def test_large_agent_count(self):
        """Telemetry should handle large agent counts."""
        per_agent = {f"agent-{i}": float(i * 100) for i in range(1000)}
        telemetry = FanOutTelemetry(
            agent_count=1000,
            per_agent_duration_ms=per_agent,
            wave_count=10,
            total_phase_duration_ms=100000.0,
            merge_duration_ms=5000.0,
        )
        assert telemetry.agent_count == 1000
        assert len(telemetry.per_agent_duration_ms) == 1000
        log_dict = telemetry.to_log_dict()
        assert log_dict["agent_count"] == 1000

    def test_very_small_durations(self):
        """Telemetry should handle very small duration values."""
        telemetry = FanOutTelemetry(
            agent_count=1,
            per_agent_duration_ms={"agent-1": 0.001},
            wave_count=1,
            total_phase_duration_ms=0.001,
            merge_duration_ms=0.0001,
        )
        log_dict = telemetry.to_log_dict()
        json_str = json.dumps(log_dict)
        parsed = json.loads(json_str)
        assert parsed["per_agent_duration_ms"]["agent-1"] == 0.001

    def test_zero_wave_count(self):
        """Telemetry should handle zero wave count (edge case)."""
        telemetry = FanOutTelemetry(
            agent_count=0,
            per_agent_duration_ms={},
            wave_count=0,
            total_phase_duration_ms=0.0,
            merge_duration_ms=0.0,
        )
        assert telemetry.wave_count == 0
        log_dict = telemetry.to_log_dict()
        assert log_dict["wave_count"] == 0

    def test_special_agent_ids(self):
        """Telemetry should handle special characters in agent IDs."""
        per_agent = {
            "db-architect:postgresql": 1000.0,
            "frontend/next-js-architect": 2000.0,
            "ux.requirement.1": 1500.0,
            "task_123_engineer": 500.0,
        }
        telemetry = FanOutTelemetry(
            agent_count=4,
            per_agent_duration_ms=per_agent,
            wave_count=2,
            total_phase_duration_ms=5000.0,
            merge_duration_ms=100.0,
        )
        log_dict = telemetry.to_log_dict()
        json_str = json.dumps(log_dict)
        assert json_str is not None
        parsed = json.loads(json_str)
        assert parsed["per_agent_duration_ms"]["db-architect:postgresql"] == 1000.0
