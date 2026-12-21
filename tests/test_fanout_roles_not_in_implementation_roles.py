"""Test that fan-out specialist roles are planning roles, not implementation roles."""

import pytest

from orchestrator.models import AgentRole
from orchestrator.workflow_engine import _IMPLEMENTATION_ROLES


class TestFanoutRolesNotInImplementationRoles:
    """Verify the 8 new fan-out specialist roles are NOT in _IMPLEMENTATION_ROLES.

    These are planning/coordination roles that spawn parallel agents, not
    implementation roles that execute code. This test prevents regression if
    someone mistakenly adds them to _IMPLEMENTATION_ROLES.
    """

    # The 8 new fan-out specialist roles from TASK-004
    FANOUT_ROLES = {
        AgentRole.NEXTJS_ARCHITECT,
        AgentRole.DATABASE_ARCHITECT_SPECIALIST,
        AgentRole.NESTJS_ARCHITECT,
        AgentRole.FLUTTER_ARCHITECT,
        AgentRole.LLM_AGENTIC_ARCHITECT,
        AgentRole.PER_REQUIREMENT_UX_AGENT,
        AgentRole.PER_REQUIREMENT_ENG_PLANNER,
        AgentRole.PER_TASK_AGENT,
    }

    def test_no_fanout_roles_in_implementation_roles(self):
        """Verify none of the 8 fan-out roles are in _IMPLEMENTATION_ROLES."""
        implementation_role_values = _IMPLEMENTATION_ROLES

        for fanout_role in self.FANOUT_ROLES:
            role_value = fanout_role.value
            assert (
                role_value not in implementation_role_values
            ), f"Fan-out role {fanout_role.value} should NOT be in _IMPLEMENTATION_ROLES"

    def test_fanout_roles_are_distinct_from_implementation_roles(self):
        """Verify that fan-out roles are semantically distinct from implementation roles."""
        # Extract role values from _IMPLEMENTATION_ROLES
        implementation_role_set = set(_IMPLEMENTATION_ROLES)
        fanout_role_values = {role.value for role in self.FANOUT_ROLES}

        # No overlap
        overlap = implementation_role_set & fanout_role_values
        assert (
            len(overlap) == 0
        ), f"Found unexpected overlap: {overlap}"

    def test_all_8_fanout_roles_exist_in_agentroleenum(self):
        """Verify all 8 fan-out roles exist in AgentRole enum."""
        # This ensures the enum values haven't been removed
        existing_roles = {role.value for role in AgentRole}

        for fanout_role in self.FANOUT_ROLES:
            assert (
                fanout_role.value in existing_roles
            ), f"Fan-out role {fanout_role.value} not found in AgentRole enum"

    def test_fanout_role_count(self):
        """Verify we have exactly 8 fan-out roles."""
        assert (
            len(self.FANOUT_ROLES) == 8
        ), f"Expected 8 fan-out roles, got {len(self.FANOUT_ROLES)}"

    def test_fanout_roles_have_correct_values(self):
        """Verify fan-out roles have the expected string values."""
        expected_values = {
            "nextjs_architect",
            "database_architect_specialist",
            "nestjs_architect",
            "flutter_architect",
            "llm_agentic_architect",
            "per_requirement_ux_agent",
            "per_requirement_eng_planner",
            "per_task_agent",
        }

        actual_values = {role.value for role in self.FANOUT_ROLES}
        assert (
            actual_values == expected_values
        ), f"Fan-out role values mismatch.\nExpected: {expected_values}\nGot: {actual_values}"
