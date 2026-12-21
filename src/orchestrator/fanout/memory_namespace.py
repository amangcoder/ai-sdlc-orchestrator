"""MemoryNamespaceManager enforces scoped namespace key uniqueness for claude-flow memory writes.

This module provides a simple registry that prevents namespace collisions between parallel
agents within a fan-out phase. Each agent writes to a unique namespace key (e.g.,
arch/frontend, ux/req-001, tasks/TASK-001, eng-plan/req-001). The manager ensures no two
agents share the same key and provides helpers to construct well-known namespace paths.

This module has zero dependencies on external code and is designed for O(1) namespace lookup.

Example:
    >>> manager = MemoryNamespaceManager(phase="architecture")
    >>> manager.register("arch_frontend_agent", "arch/frontend")
    >>> manager.get_key("arch_frontend_agent")
    'arch/frontend'
    >>> manager.seed_prefix()
    'seed/architecture'
"""

from __future__ import annotations


class MemoryNamespaceManager:
    """Enforces scoped namespace key uniqueness for fan-out agent memory writes.

    Prevents accidental namespace collisions by validating that no two agents
    within a phase attempt to register the same namespace key. Provides O(1)
    lookup of agent→namespace mappings via an internal dict.

    Attributes:
        phase: The phase name (e.g., 'architecture', 'engineering_plan', 'ux', 'task_breakdown')
        _agent_to_key: Dict mapping agent_id → namespace_key for fast lookup
        _registered_keys: Set of all registered keys for collision detection
        _key_order: List maintaining insertion order of registered keys (for all_keys())
    """

    def __init__(self, phase: str) -> None:
        """Initialize the namespace manager for a given phase.

        Args:
            phase: The pipeline phase name (e.g., 'architecture', 'engineering_plan', 'ux')
        """
        self.phase = phase
        self._agent_to_key: dict[str, str] = {}
        self._registered_keys: set[str] = set()
        self._key_order: list[str] = []

    def register(self, agent_id: str, namespace_key: str) -> None:
        """Register an agent's namespace key, raising ValueError if already registered.

        Ensures that each namespace key is unique within a phase. Raises a clear
        error if a duplicate key is attempted, preventing silent collisions.

        Args:
            agent_id: Unique identifier for the agent (e.g., 'arch_frontend_agent')
            namespace_key: The scoped namespace key for this agent's memory writes
                          (e.g., 'arch/frontend', 'ux/req-001')

        Raises:
            ValueError: If the namespace_key is already registered by another agent
        """
        # Check if this key is already registered by a different agent
        if namespace_key in self._registered_keys:
            existing_agent = next(
                agent for agent, key in self._agent_to_key.items()
                if key == namespace_key
            )
            raise ValueError(
                f"Namespace key '{namespace_key}' already registered by agent "
                f"'{existing_agent}' in phase '{self.phase}'. "
                f"Cannot register agent '{agent_id}' with duplicate key."
            )

        # Register the mapping and track the key
        self._agent_to_key[agent_id] = namespace_key
        self._registered_keys.add(namespace_key)
        self._key_order.append(namespace_key)

    def get_key(self, agent_id: str) -> str:
        """Retrieve the namespace key for a given agent.

        Args:
            agent_id: The agent identifier

        Returns:
            The namespace key registered for this agent

        Raises:
            KeyError: If the agent_id has not been registered
        """
        return self._agent_to_key[agent_id]

    def seed_prefix(self) -> str:
        """Return the well-known seed memory prefix for this phase.

        The seed prefix is used by FanOutCoordinator to store upstream context
        (PRD, requirements, task list, etc.) that all agents in the phase read
        at startup.

        Returns:
            The seed prefix in the format 'seed/<phase>'
            (e.g., 'seed/architecture', 'seed/engineering_plan')
        """
        return f"seed/{self.phase}"

    def all_keys(self) -> list[str]:
        """Return a list of all registered namespace keys in insertion order.

        Useful for debugging, telemetry, and verification that all expected
        agents have been registered.

        Returns:
            List of all registered namespace keys, in the order they were registered
        """
        return self._key_order.copy()
