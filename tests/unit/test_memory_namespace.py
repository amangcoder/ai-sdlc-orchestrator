"""Unit tests for src/orchestrator/fanout/memory_namespace.py.

All tests are pure in-memory using pytest fixtures. No external dependencies.

Covers:
- AC-001: register() successfully stores and can be retrieved via get_key()
- AC-002: register() raises ValueError with clear message on duplicate key
- AC-003: seed_prefix() returns correct format for each phase
- AC-004: all_keys() returns list of all registered keys in insertion order
- AC-005: Multiple agents can be registered with different keys in same phase
- Edge cases: empty manager, single agent, many agents, different phase names
"""

from __future__ import annotations

import pytest

from orchestrator.fanout.memory_namespace import MemoryNamespaceManager


class TestMemoryNamespaceManagerInit:
    """Test __init__ and basic manager setup."""

    def test_init_stores_phase_name(self) -> None:
        """__init__ correctly stores the phase name."""
        manager = MemoryNamespaceManager(phase="architecture")
        assert manager.phase == "architecture"

    def test_init_creates_empty_registries(self) -> None:
        """__init__ creates empty internal registries."""
        manager = MemoryNamespaceManager(phase="engineering_plan")
        assert manager._agent_to_key == {}
        assert manager._registered_keys == set()
        assert manager._key_order == []

    def test_init_with_different_phases(self) -> None:
        """__init__ works correctly with different phase names."""
        phases = ["architecture", "engineering_plan", "ux", "task_breakdown"]
        for phase in phases:
            manager = MemoryNamespaceManager(phase=phase)
            assert manager.phase == phase


class TestRegisterAndGetKey:
    """Test register() and get_key() methods."""

    def test_register_single_agent_and_retrieve(self) -> None:
        """AC-001: register() stores and get_key() retrieves an agent's namespace."""
        manager = MemoryNamespaceManager(phase="architecture")
        manager.register("arch_frontend_agent", "arch/frontend")

        assert manager.get_key("arch_frontend_agent") == "arch/frontend"

    def test_register_multiple_agents_different_keys(self) -> None:
        """AC-005: Multiple agents can register with different keys in same phase."""
        manager = MemoryNamespaceManager(phase="architecture")

        manager.register("arch_frontend_agent", "arch/frontend")
        manager.register("arch_db_agent", "arch/database")
        manager.register("arch_backend_agent", "arch/backend")

        assert manager.get_key("arch_frontend_agent") == "arch/frontend"
        assert manager.get_key("arch_db_agent") == "arch/database"
        assert manager.get_key("arch_backend_agent") == "arch/backend"

    def test_register_overwrites_agent_with_new_key(self) -> None:
        """Registering same agent_id twice with different keys overwrites."""
        manager = MemoryNamespaceManager(phase="ux")
        manager.register("ux_agent_1", "ux/req-001")
        # Register same agent with a different key
        manager.register("ux_agent_1", "ux/req-002")

        assert manager.get_key("ux_agent_1") == "ux/req-002"

    def test_get_key_raises_keyerror_for_unregistered_agent(self) -> None:
        """get_key() raises KeyError for agents not in registry."""
        manager = MemoryNamespaceManager(phase="engineering_plan")

        with pytest.raises(KeyError):
            manager.get_key("nonexistent_agent")

    def test_register_various_namespace_formats(self) -> None:
        """register() accepts various namespace key formats."""
        manager = MemoryNamespaceManager(phase="architecture")

        test_cases = [
            ("arch_frontend_agent", "arch/frontend"),
            ("ux_req_agent", "ux/req-001"),
            ("task_agent", "tasks/TASK-001"),
            ("eng_req_agent", "eng-plan/req-001"),
        ]

        for agent_id, namespace_key in test_cases:
            manager.register(agent_id, namespace_key)
            assert manager.get_key(agent_id) == namespace_key


class TestDuplicateKeyDetection:
    """Test duplicate namespace key detection and error messages."""

    def test_register_duplicate_key_raises_valueerror(self) -> None:
        """AC-002: register() raises ValueError when key is already registered."""
        manager = MemoryNamespaceManager(phase="architecture")
        manager.register("agent_1", "arch/frontend")

        with pytest.raises(ValueError):
            manager.register("agent_2", "arch/frontend")

    def test_duplicate_key_error_message_includes_key_and_agents(self) -> None:
        """Duplicate key error message includes the key, agents, and phase."""
        manager = MemoryNamespaceManager(phase="architecture")
        manager.register("existing_agent", "arch/frontend")

        with pytest.raises(ValueError) as exc_info:
            manager.register("new_agent", "arch/frontend")

        error_msg = str(exc_info.value)
        assert "arch/frontend" in error_msg
        assert "existing_agent" in error_msg
        assert "new_agent" in error_msg
        assert "architecture" in error_msg

    def test_duplicate_key_error_with_many_agents_registered(self) -> None:
        """Duplicate key error correctly identifies the existing agent when many are registered."""
        manager = MemoryNamespaceManager(phase="ux")

        # Register several agents
        manager.register("ux_agent_1", "ux/req-001")
        manager.register("ux_agent_2", "ux/req-002")
        manager.register("ux_agent_3", "ux/req-003")

        # Try to register a duplicate key for one of the existing keys
        with pytest.raises(ValueError) as exc_info:
            manager.register("ux_agent_4", "ux/req-002")

        error_msg = str(exc_info.value)
        assert "ux/req-002" in error_msg
        assert "ux_agent_2" in error_msg  # Existing agent
        assert "ux_agent_4" in error_msg  # New agent


class TestSeedPrefix:
    """Test seed_prefix() method."""

    def test_seed_prefix_for_architecture_phase(self) -> None:
        """AC-003: seed_prefix() returns 'seed/architecture' for phase='architecture'."""
        manager = MemoryNamespaceManager(phase="architecture")
        assert manager.seed_prefix() == "seed/architecture"

    def test_seed_prefix_for_engineering_plan_phase(self) -> None:
        """AC-003: seed_prefix() returns 'seed/engineering_plan' for phase='engineering_plan'."""
        manager = MemoryNamespaceManager(phase="engineering_plan")
        assert manager.seed_prefix() == "seed/engineering_plan"

    def test_seed_prefix_for_ux_phase(self) -> None:
        """seed_prefix() returns 'seed/ux' for phase='ux'."""
        manager = MemoryNamespaceManager(phase="ux")
        assert manager.seed_prefix() == "seed/ux"

    def test_seed_prefix_for_task_breakdown_phase(self) -> None:
        """seed_prefix() returns 'seed/task_breakdown' for phase='task_breakdown'."""
        manager = MemoryNamespaceManager(phase="task_breakdown")
        assert manager.seed_prefix() == "seed/task_breakdown"

    def test_seed_prefix_with_custom_phase_name(self) -> None:
        """seed_prefix() works with any phase name."""
        manager = MemoryNamespaceManager(phase="custom_phase")
        assert manager.seed_prefix() == "seed/custom_phase"


class TestAllKeys:
    """Test all_keys() method."""

    def test_all_keys_empty_manager(self) -> None:
        """all_keys() returns empty list for unregistered manager."""
        manager = MemoryNamespaceManager(phase="architecture")
        assert manager.all_keys() == []

    def test_all_keys_single_agent(self) -> None:
        """all_keys() returns list with single key."""
        manager = MemoryNamespaceManager(phase="architecture")
        manager.register("arch_frontend_agent", "arch/frontend")

        assert manager.all_keys() == ["arch/frontend"]

    def test_all_keys_multiple_agents_insertion_order(self) -> None:
        """AC-004: all_keys() returns keys in insertion order."""
        manager = MemoryNamespaceManager(phase="architecture")

        keys_to_register = [
            ("arch_frontend_agent", "arch/frontend"),
            ("arch_db_agent", "arch/database"),
            ("arch_backend_agent", "arch/backend"),
            ("arch_flutter_agent", "arch/flutter"),
        ]

        for agent_id, namespace_key in keys_to_register:
            manager.register(agent_id, namespace_key)

        expected_keys = [key for _, key in keys_to_register]
        assert manager.all_keys() == expected_keys

    def test_all_keys_returns_copy(self) -> None:
        """all_keys() returns a copy, not the internal list."""
        manager = MemoryNamespaceManager(phase="ux")
        manager.register("ux_agent_1", "ux/req-001")

        keys = manager.all_keys()
        keys.append("modified/key")  # Modify the returned list

        # Internal list should not be affected
        assert manager.all_keys() == ["ux/req-001"]

    def test_all_keys_with_many_agents(self) -> None:
        """all_keys() correctly returns all keys for many agents."""
        manager = MemoryNamespaceManager(phase="engineering_plan")

        # Register many agents
        for i in range(20):
            manager.register(f"agent_{i}", f"req/req-{i:03d}")

        all_keys = manager.all_keys()
        assert len(all_keys) == 20
        assert all_keys == [f"req/req-{i:03d}" for i in range(20)]


class TestIntegration:
    """Integration tests covering multiple methods together."""

    def test_full_workflow_architecture_phase(self) -> None:
        """Full workflow: initialize, register multiple agents, seed_prefix, all_keys."""
        manager = MemoryNamespaceManager(phase="architecture")

        # Register all specialist architects
        manager.register("nextjs_arch", "arch/frontend")
        manager.register("db_arch", "arch/database")
        manager.register("nestjs_arch", "arch/backend")
        manager.register("flutter_arch", "arch/flutter")
        manager.register("llm_arch", "arch/llm_agentic")

        # Verify all can be retrieved
        assert manager.get_key("nextjs_arch") == "arch/frontend"
        assert manager.get_key("db_arch") == "arch/database"
        assert manager.get_key("nestjs_arch") == "arch/backend"

        # Verify seed prefix
        assert manager.seed_prefix() == "seed/architecture"

        # Verify all keys in order
        all_keys = manager.all_keys()
        assert len(all_keys) == 5
        assert all_keys[0] == "arch/frontend"
        assert all_keys[-1] == "arch/llm_agentic"

    def test_collision_detection_across_multiple_registrations(self) -> None:
        """Collision detection works correctly when many agents are registered."""
        manager = MemoryNamespaceManager(phase="task_breakdown")

        # Register tasks
        for i in range(10):
            manager.register(f"task_agent_{i}", f"tasks/TASK-{i:03d}")

        # Attempt to register duplicate key for a middle task
        with pytest.raises(ValueError) as exc_info:
            manager.register("task_agent_new", "tasks/TASK-005")

        assert "TASK-005" in str(exc_info.value)
        assert "task_agent_5" in str(exc_info.value)

    def test_multiple_managers_for_different_phases(self) -> None:
        """Multiple managers for different phases work independently."""
        arch_manager = MemoryNamespaceManager(phase="architecture")
        ux_manager = MemoryNamespaceManager(phase="ux")

        arch_manager.register("arch_agent", "arch/frontend")
        ux_manager.register("ux_agent", "ux/req-001")

        # Each manager maintains independent state
        assert arch_manager.get_key("arch_agent") == "arch/frontend"
        assert ux_manager.get_key("ux_agent") == "ux/req-001"

        # Seed prefixes are different
        assert arch_manager.seed_prefix() == "seed/architecture"
        assert ux_manager.seed_prefix() == "seed/ux"

        # All keys are separate
        assert arch_manager.all_keys() == ["arch/frontend"]
        assert ux_manager.all_keys() == ["ux/req-001"]

    def test_can_register_agent_with_same_key_in_different_phase(self) -> None:
        """Same namespace key can be used in different phase managers."""
        manager1 = MemoryNamespaceManager(phase="architecture")
        manager2 = MemoryNamespaceManager(phase="ux")

        # Same key is allowed in different phases
        manager1.register("agent_a", "arch/frontend")
        manager2.register("agent_b", "arch/frontend")

        assert manager1.get_key("agent_a") == "arch/frontend"
        assert manager2.get_key("agent_b") == "arch/frontend"
