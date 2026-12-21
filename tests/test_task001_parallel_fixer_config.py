"""Tests for TASK-001: Parallel Fixer Configuration and Telemetry Models."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from pydantic import ValidationError

from orchestrator.models import (
    CrashEvent,
    FixerConfig,
    ParallelFixerRoundRecord,
    RunState,
    RunStatus,
    WorkflowType,
)


class TestParallelFixerRoundRecord:
    """Test the new ParallelFixerRoundRecord model."""

    def test_parallel_fixer_round_record_valid_instantiation(self):
        """REQ-009: ParallelFixerRoundRecord model exists with all required fields."""
        record = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=3,
            agents_spawned=3,
            agents_succeeded=2,
            agents_failed=1,
            total_cost_usd=15.50,
        )
        assert record.cycle_index == 1
        assert record.clusters_detected == 3
        assert record.agents_spawned == 3
        assert record.agents_succeeded == 2
        assert record.agents_failed == 1
        assert record.total_cost_usd == 15.50

    def test_parallel_fixer_round_record_zero_values(self):
        """Test ParallelFixerRoundRecord with zero metrics (single cluster case)."""
        record = ParallelFixerRoundRecord(
            cycle_index=0,
            clusters_detected=1,
            agents_spawned=0,
            agents_succeeded=0,
            agents_failed=0,
            total_cost_usd=0.0,
        )
        assert record.clusters_detected == 1
        assert record.agents_spawned == 0

    def test_parallel_fixer_round_record_serialization(self):
        """Test that ParallelFixerRoundRecord can be serialized to JSON."""
        record = ParallelFixerRoundRecord(
            cycle_index=2,
            clusters_detected=2,
            agents_spawned=2,
            agents_succeeded=2,
            agents_failed=0,
            total_cost_usd=10.0,
        )
        json_data = record.model_dump_json()
        assert json_data
        # Verify deserialization
        record2 = ParallelFixerRoundRecord.model_validate_json(json_data)
        assert record2.cycle_index == 2
        assert record2.clusters_detected == 2


class TestFixerConfigParallelFields:
    """Test the new parallel fixer fields in FixerConfig."""

    def test_fixer_config_default_parallel_fixers_true(self):
        """REQ-006: FixerConfig.parallel_fixers exists with default=True."""
        config = FixerConfig()
        assert config.parallel_fixers is True
        assert hasattr(config, "parallel_fixers")

    def test_fixer_config_parallel_fixers_can_be_false(self):
        """REQ-006: FixerConfig.parallel_fixers can be set to False."""
        config = FixerConfig(parallel_fixers=False)
        assert config.parallel_fixers is False

    def test_fixer_config_max_parallel_fixers_default(self):
        """REQ-010: FixerConfig.max_parallel_fixers exists with default=5."""
        config = FixerConfig()
        assert config.max_parallel_fixers == 5

    def test_fixer_config_max_parallel_fixers_valid_range(self):
        """REQ-010: FixerConfig accepts valid max_parallel_fixers values."""
        # Test minimum
        config = FixerConfig(max_parallel_fixers=1)
        assert config.max_parallel_fixers == 1

        # Test maximum
        config = FixerConfig(max_parallel_fixers=10)
        assert config.max_parallel_fixers == 10

        # Test middle value
        config = FixerConfig(max_parallel_fixers=5)
        assert config.max_parallel_fixers == 5

    def test_fixer_config_max_parallel_fixers_rejects_above_max(self):
        """REQ-010: Pydantic rejects max_parallel_fixers values above 10."""
        with pytest.raises(ValidationError) as exc_info:
            FixerConfig(max_parallel_fixers=11)
        assert "less than or equal to 10" in str(exc_info.value)

    def test_fixer_config_max_parallel_fixers_rejects_zero(self):
        """REQ-010: Pydantic rejects max_parallel_fixers value of 0."""
        with pytest.raises(ValidationError) as exc_info:
            FixerConfig(max_parallel_fixers=0)
        assert "greater than or equal to 1" in str(exc_info.value)

    def test_fixer_config_max_parallel_fixers_rejects_negative(self):
        """REQ-010: Pydantic rejects negative max_parallel_fixers."""
        with pytest.raises(ValidationError):
            FixerConfig(max_parallel_fixers=-1)

    def test_fixer_config_with_all_fields(self):
        """Test FixerConfig with all fields including new parallel fixer fields."""
        config = FixerConfig(
            enabled=True,
            max_attempts=3,
            speed_modes=["fast", "thorough"],
            model="opus",
            escalation_model="opus",
            parallel_fixers=True,
            max_parallel_fixers=8,
        )
        assert config.enabled is True
        assert config.max_attempts == 3
        assert config.parallel_fixers is True
        assert config.max_parallel_fixers == 8

    def test_fixer_config_extra_forbid(self):
        """Test that FixerConfig rejects extra fields due to model_config."""
        with pytest.raises(ValidationError) as exc_info:
            FixerConfig(enabled=True, unknown_field="should fail")
        assert "extra_forbidden" in str(exc_info.value).lower() or "extra" in str(
            exc_info.value
        ).lower()


class TestFixerConfigBackwardCompatibility:
    """Test backward compatibility of FixerConfig with existing JSON."""

    def test_deserialize_old_config_without_new_fields(self):
        """Existing FixerConfig JSON without new fields deserialises without error."""
        old_config_dict = {
            "enabled": False,
            "max_attempts": 2,
            "speed_modes": ["thorough", "paranoid"],
            "model": "sonnet",
            "escalation_model": "opus",
        }
        # Should not raise ValidationError
        config = FixerConfig(**old_config_dict)
        assert config.enabled is False
        assert config.parallel_fixers is True  # default
        assert config.max_parallel_fixers == 5  # default

    def test_deserialize_old_config_json_string(self):
        """Test deserializing old FixerConfig from JSON string."""
        old_config_json = json.dumps(
            {
                "enabled": True,
                "max_attempts": 3,
                "speed_modes": ["thorough"],
                "model": "opus",
                "escalation_model": "opus",
            }
        )
        config = FixerConfig.model_validate_json(old_config_json)
        assert config.enabled is True
        assert config.max_attempts == 3
        # New fields should have defaults
        assert config.parallel_fixers is True
        assert config.max_parallel_fixers == 5

    def test_roundtrip_serialization_new_fields(self):
        """Test that new fields are preserved in serialization/deserialization."""
        config = FixerConfig(
            enabled=True,
            parallel_fixers=False,
            max_parallel_fixers=3,
        )
        json_str = config.model_dump_json()
        config2 = FixerConfig.model_validate_json(json_str)
        assert config2.parallel_fixers is False
        assert config2.max_parallel_fixers == 3


class TestRunStateWithParallelFixerRounds:
    """Test RunState integration with parallel fixer telemetry."""

    def test_runstate_parallel_fixer_rounds_default(self):
        """REQ-009: RunState.parallel_fixer_rounds is a list defaulting to empty."""
        run_state = RunState(
            run_id="test-123",
            feature_request="Add new feature",
            workspace_dir="/workspace",
        )
        assert hasattr(run_state, "parallel_fixer_rounds")
        assert run_state.parallel_fixer_rounds == []

    def test_runstate_parallel_fixer_rounds_accepts_list(self):
        """Test that RunState can hold a list of ParallelFixerRoundRecords."""
        record1 = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=2,
            agents_spawned=2,
            agents_succeeded=2,
            agents_failed=0,
            total_cost_usd=5.0,
        )
        record2 = ParallelFixerRoundRecord(
            cycle_index=2,
            clusters_detected=1,
            agents_spawned=1,
            agents_succeeded=1,
            agents_failed=0,
            total_cost_usd=2.5,
        )
        run_state = RunState(
            run_id="test-456",
            feature_request="Fix bugs",
            workspace_dir="/workspace",
            parallel_fixer_rounds=[record1, record2],
        )
        assert len(run_state.parallel_fixer_rounds) == 2
        assert run_state.parallel_fixer_rounds[0].cycle_index == 1
        assert run_state.parallel_fixer_rounds[1].cycle_index == 2

    def test_runstate_parallel_fixer_rounds_with_dict_data(self):
        """Test that RunState can ingest ParallelFixerRoundRecord as dict."""
        run_state = RunState(
            run_id="test-789",
            feature_request="Refactor code",
            workspace_dir="/workspace",
            parallel_fixer_rounds=[
                {
                    "cycle_index": 1,
                    "clusters_detected": 3,
                    "agents_spawned": 3,
                    "agents_succeeded": 2,
                    "agents_failed": 1,
                    "total_cost_usd": 12.75,
                }
            ],
        )
        assert len(run_state.parallel_fixer_rounds) == 1
        assert run_state.parallel_fixer_rounds[0].cycle_index == 1
        assert run_state.parallel_fixer_rounds[0].agents_failed == 1

    def test_runstate_serialization_with_parallel_fixer_rounds(self):
        """Test that RunState serializes correctly with parallel_fixer_rounds."""
        record = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=2,
            agents_spawned=2,
            agents_succeeded=1,
            agents_failed=1,
            total_cost_usd=8.0,
        )
        run_state = RunState(
            run_id="test-serialize",
            feature_request="Test serialization",
            workspace_dir="/workspace",
            parallel_fixer_rounds=[record],
        )
        json_str = run_state.model_dump_json()
        run_state2 = RunState.model_validate_json(json_str)
        assert len(run_state2.parallel_fixer_rounds) == 1
        assert run_state2.parallel_fixer_rounds[0].cycle_index == 1

    def test_runstate_appending_parallel_fixer_records(self):
        """Test appending parallel fixer records to RunState."""
        run_state = RunState(
            run_id="test-append",
            feature_request="Test append",
            workspace_dir="/workspace",
        )
        record1 = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=1,
            agents_spawned=1,
            agents_succeeded=1,
            agents_failed=0,
            total_cost_usd=3.0,
        )
        run_state.parallel_fixer_rounds.append(record1)
        assert len(run_state.parallel_fixer_rounds) == 1
        assert run_state.parallel_fixer_rounds[0].total_cost_usd == 3.0

    def test_runstate_multiple_parallel_rounds_and_cost_tracking(self):
        """Test tracking multiple parallel fixer rounds with cumulative cost."""
        run_state = RunState(
            run_id="test-multi-round",
            feature_request="Multi-round test",
            workspace_dir="/workspace",
        )
        # First round: 3 clusters, 2 succeeded, 1 failed
        run_state.parallel_fixer_rounds.append(
            ParallelFixerRoundRecord(
                cycle_index=1,
                clusters_detected=3,
                agents_spawned=3,
                agents_succeeded=2,
                agents_failed=1,
                total_cost_usd=10.0,
            )
        )
        # Second round: 2 clusters, both succeeded
        run_state.parallel_fixer_rounds.append(
            ParallelFixerRoundRecord(
                cycle_index=2,
                clusters_detected=2,
                agents_spawned=2,
                agents_succeeded=2,
                agents_failed=0,
                total_cost_usd=5.0,
            )
        )
        assert len(run_state.parallel_fixer_rounds) == 2
        total_cost = sum(r.total_cost_usd for r in run_state.parallel_fixer_rounds)
        assert total_cost == 15.0


class TestAcceptanceCriteria:
    """Test all acceptance criteria from the task."""

    def test_req006_parallel_fixers_field_exists(self):
        """REQ-006: FixerConfig.parallel_fixers exists with default=True and can be set to False."""
        config_default = FixerConfig()
        assert config_default.parallel_fixers is True

        config_false = FixerConfig(parallel_fixers=False)
        assert config_false.parallel_fixers is False

    def test_req010_max_parallel_fixers_validation(self):
        """REQ-010: FixerConfig.max_parallel_fixers exists with default=5 and Pydantic rejects values above 10."""
        config_default = FixerConfig()
        assert config_default.max_parallel_fixers == 5

        # Valid upper bound
        config_max = FixerConfig(max_parallel_fixers=10)
        assert config_max.max_parallel_fixers == 10

        # Invalid: above 10
        with pytest.raises(ValidationError):
            FixerConfig(max_parallel_fixers=11)

    def test_req009_parallel_fixer_round_record_and_runstate(self):
        """REQ-009: ParallelFixerRoundRecord model exists with all required fields; RunState.parallel_fixer_rounds is a list of these records defaulting to empty."""
        # Verify ParallelFixerRoundRecord exists with all fields
        record = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=2,
            agents_spawned=2,
            agents_succeeded=1,
            agents_failed=1,
            total_cost_usd=7.5,
        )
        assert hasattr(record, "cycle_index")
        assert hasattr(record, "clusters_detected")
        assert hasattr(record, "agents_spawned")
        assert hasattr(record, "agents_succeeded")
        assert hasattr(record, "agents_failed")
        assert hasattr(record, "total_cost_usd")

        # Verify RunState.parallel_fixer_rounds exists and defaults to empty
        run_state = RunState(
            run_id="test",
            feature_request="test",
            workspace_dir="/workspace",
        )
        assert hasattr(run_state, "parallel_fixer_rounds")
        assert run_state.parallel_fixer_rounds == []

    def test_backward_compatibility_old_fixer_config_deserializes(self):
        """Existing FixerConfig JSON without the new fields deserialises without error."""
        old_config = {
            "enabled": False,
            "max_attempts": 2,
            "speed_modes": ["thorough", "paranoid"],
            "model": "sonnet",
            "escalation_model": "opus",
        }
        # Should not raise any error
        config = FixerConfig(**old_config)
        # New fields should use defaults
        assert config.parallel_fixers is True
        assert config.max_parallel_fixers == 5
