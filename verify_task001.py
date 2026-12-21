#!/usr/bin/env python
"""Quick verification script for TASK-001 implementation."""

import json
from orchestrator.models import (
    FixerConfig,
    ParallelFixerRoundRecord,
    RunState,
)

print("=" * 60)
print("TASK-001 Verification Script")
print("=" * 60)

# Test 1: ParallelFixerRoundRecord
print("\n1. Testing ParallelFixerRoundRecord...")
try:
    record = ParallelFixerRoundRecord(
        cycle_index=1,
        clusters_detected=3,
        agents_spawned=3,
        agents_succeeded=2,
        agents_failed=1,
        total_cost_usd=15.50,
    )
    print(f"   ✓ ParallelFixerRoundRecord created: {record}")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 2: FixerConfig with new fields
print("\n2. Testing FixerConfig with new fields...")
try:
    config = FixerConfig(parallel_fixers=True, max_parallel_fixers=5)
    print(f"   ✓ FixerConfig created with parallel_fixers={config.parallel_fixers}")
    print(f"   ✓ FixerConfig.max_parallel_fixers={config.max_parallel_fixers}")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 3: FixerConfig defaults
print("\n3. Testing FixerConfig defaults...")
try:
    config = FixerConfig()
    assert config.parallel_fixers is True, "parallel_fixers should default to True"
    assert config.max_parallel_fixers == 5, "max_parallel_fixers should default to 5"
    print(f"   ✓ parallel_fixers defaults to {config.parallel_fixers}")
    print(f"   ✓ max_parallel_fixers defaults to {config.max_parallel_fixers}")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 4: FixerConfig validation (max > 10 should fail)
print("\n4. Testing FixerConfig validation...")
try:
    config = FixerConfig(max_parallel_fixers=11)
    print(f"   ✗ Should have rejected max_parallel_fixers=11")
except Exception as e:
    print(f"   ✓ Correctly rejected invalid value: {type(e).__name__}")

# Test 5: FixerConfig backward compatibility
print("\n5. Testing FixerConfig backward compatibility...")
try:
    old_config_dict = {
        "enabled": False,
        "max_attempts": 2,
        "speed_modes": ["thorough", "paranoid"],
        "model": "sonnet",
        "escalation_model": "opus",
    }
    config = FixerConfig(**old_config_dict)
    assert config.parallel_fixers is True, "New field should have default"
    assert config.max_parallel_fixers == 5, "New field should have default"
    print(f"   ✓ Old FixerConfig dict deserializes successfully")
    print(f"   ✓ New fields get correct defaults")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 6: FixerConfig JSON serialization (old format)
print("\n6. Testing FixerConfig JSON backward compatibility...")
try:
    old_config_json = json.dumps({
        "enabled": True,
        "max_attempts": 3,
        "speed_modes": ["thorough"],
        "model": "opus",
        "escalation_model": "opus",
    })
    config = FixerConfig.model_validate_json(old_config_json)
    assert config.parallel_fixers is True, "New field should have default"
    assert config.max_parallel_fixers == 5, "New field should have default"
    print(f"   ✓ Old FixerConfig JSON deserializes successfully")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 7: RunState with parallel_fixer_rounds
print("\n7. Testing RunState.parallel_fixer_rounds...")
try:
    run_state = RunState(
        run_id="test-123",
        feature_request="Add new feature",
        workspace_dir="/workspace",
    )
    assert hasattr(run_state, "parallel_fixer_rounds"), "Should have field"
    assert run_state.parallel_fixer_rounds == [], "Should default to empty list"
    print(f"   ✓ RunState.parallel_fixer_rounds exists and defaults to []")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 8: RunState with parallel_fixer_rounds data
print("\n8. Testing RunState.parallel_fixer_rounds with data...")
try:
    record = ParallelFixerRoundRecord(
        cycle_index=1,
        clusters_detected=2,
        agents_spawned=2,
        agents_succeeded=2,
        agents_failed=0,
        total_cost_usd=5.0,
    )
    run_state = RunState(
        run_id="test-456",
        feature_request="Fix bugs",
        workspace_dir="/workspace",
        parallel_fixer_rounds=[record],
    )
    assert len(run_state.parallel_fixer_rounds) == 1, "Should have 1 record"
    assert run_state.parallel_fixer_rounds[0].cycle_index == 1
    print(f"   ✓ RunState accepts parallel_fixer_rounds list")
    print(f"   ✓ Records are properly stored and accessible")
except Exception as e:
    print(f"   ✗ Failed: {e}")

# Test 9: FixerConfig extra='forbid'
print("\n9. Testing FixerConfig extra='forbid'...")
try:
    config = FixerConfig(enabled=True, unknown_field="should fail")
    print(f"   ✗ Should have rejected unknown field")
except Exception as e:
    if "extra" in str(e).lower():
        print(f"   ✓ Correctly rejected unknown field due to extra='forbid'")
    else:
        print(f"   ? Rejected but unclear reason: {e}")

print("\n" + "=" * 60)
print("All verifications complete!")
print("=" * 60)
