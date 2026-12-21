#!/usr/bin/env python3
"""Quick sanity check for TASK-001 implementation."""

import sys
import traceback

def test_imports():
    """Test that all new models can be imported."""
    try:
        from orchestrator.models import (
            ParallelFixerRoundRecord,
            FixerConfig,
            RunState,
        )
        print("✓ All imports successful")
        return True
    except ImportError as e:
        print(f"✗ Import failed: {e}")
        traceback.print_exc()
        return False

def test_parallel_fixer_round_record():
    """Test ParallelFixerRoundRecord instantiation."""
    try:
        from orchestrator.models import ParallelFixerRoundRecord

        record = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=2,
            agents_spawned=2,
            agents_succeeded=2,
            agents_failed=0,
            total_cost_usd=5.0,
        )

        assert record.cycle_index == 1
        assert record.clusters_detected == 2
        assert record.agents_spawned == 2
        assert record.agents_succeeded == 2
        assert record.agents_failed == 0
        assert record.total_cost_usd == 5.0

        print("✓ ParallelFixerRoundRecord works correctly")
        return True
    except Exception as e:
        print(f"✗ ParallelFixerRoundRecord test failed: {e}")
        traceback.print_exc()
        return False

def test_fixer_config_defaults():
    """Test FixerConfig defaults for new fields."""
    try:
        from orchestrator.models import FixerConfig

        config = FixerConfig()
        assert config.parallel_fixers is True, f"Expected parallel_fixers=True, got {config.parallel_fixers}"
        assert config.max_parallel_fixers == 5, f"Expected max_parallel_fixers=5, got {config.max_parallel_fixers}"

        print(f"✓ FixerConfig defaults correct: parallel_fixers={config.parallel_fixers}, max_parallel_fixers={config.max_parallel_fixers}")
        return True
    except Exception as e:
        print(f"✗ FixerConfig defaults test failed: {e}")
        traceback.print_exc()
        return False

def test_fixer_config_validation():
    """Test FixerConfig validation constraints."""
    try:
        from orchestrator.models import FixerConfig
        from pydantic import ValidationError

        # Valid: max_parallel_fixers = 10
        config = FixerConfig(max_parallel_fixers=10)
        assert config.max_parallel_fixers == 10

        # Valid: max_parallel_fixers = 1
        config = FixerConfig(max_parallel_fixers=1)
        assert config.max_parallel_fixers == 1

        # Invalid: max_parallel_fixers = 11
        try:
            config = FixerConfig(max_parallel_fixers=11)
            print(f"✗ Should have rejected max_parallel_fixers=11")
            return False
        except ValidationError:
            pass  # Expected

        # Invalid: max_parallel_fixers = 0
        try:
            config = FixerConfig(max_parallel_fixers=0)
            print(f"✗ Should have rejected max_parallel_fixers=0")
            return False
        except ValidationError:
            pass  # Expected

        print("✓ FixerConfig validation works correctly")
        return True
    except Exception as e:
        print(f"✗ FixerConfig validation test failed: {e}")
        traceback.print_exc()
        return False

def test_runstate_parallel_fixer_rounds():
    """Test RunState parallel_fixer_rounds field."""
    try:
        from orchestrator.models import RunState, ParallelFixerRoundRecord

        run_state = RunState(
            run_id="test-123",
            feature_request="Test",
            workspace_dir="/workspace",
        )

        assert hasattr(run_state, "parallel_fixer_rounds"), "RunState missing parallel_fixer_rounds"
        assert run_state.parallel_fixer_rounds == [], f"Expected empty list, got {run_state.parallel_fixer_rounds}"

        # Add a record
        record = ParallelFixerRoundRecord(
            cycle_index=1,
            clusters_detected=2,
            agents_spawned=2,
            agents_succeeded=2,
            agents_failed=0,
            total_cost_usd=5.0,
        )
        run_state.parallel_fixer_rounds.append(record)

        assert len(run_state.parallel_fixer_rounds) == 1
        assert run_state.parallel_fixer_rounds[0].cycle_index == 1

        print("✓ RunState parallel_fixer_rounds works correctly")
        return True
    except Exception as e:
        print(f"✗ RunState test failed: {e}")
        traceback.print_exc()
        return False

def test_backward_compatibility():
    """Test backward compatibility with old configs."""
    try:
        from orchestrator.models import FixerConfig

        # Old config format without new fields
        old_config = {
            "enabled": False,
            "max_attempts": 2,
            "speed_modes": ["thorough", "paranoid"],
            "model": "sonnet",
            "escalation_model": "opus",
        }

        config = FixerConfig(**old_config)
        assert config.parallel_fixers is True, "New field should default to True"
        assert config.max_parallel_fixers == 5, "New field should default to 5"

        print("✓ Backward compatibility verified")
        return True
    except Exception as e:
        print(f"✗ Backward compatibility test failed: {e}")
        traceback.print_exc()
        return False

if __name__ == "__main__":
    print("=" * 60)
    print("TASK-001 Quick Sanity Check")
    print("=" * 60)

    tests = [
        ("Imports", test_imports),
        ("ParallelFixerRoundRecord", test_parallel_fixer_round_record),
        ("FixerConfig Defaults", test_fixer_config_defaults),
        ("FixerConfig Validation", test_fixer_config_validation),
        ("RunState Fields", test_runstate_parallel_fixer_rounds),
        ("Backward Compatibility", test_backward_compatibility),
    ]

    results = []
    for name, test_func in tests:
        print(f"\nTesting {name}...")
        result = test_func()
        results.append((name, result))

    print("\n" + "=" * 60)
    print("Summary")
    print("=" * 60)

    passed = sum(1 for _, result in results if result)
    total = len(results)

    for name, result in results:
        status = "✓" if result else "✗"
        print(f"{status} {name}")

    print(f"\nPassed: {passed}/{total}")

    sys.exit(0 if passed == total else 1)
