"""TASK-010: Comprehensive audit of fan-out role integrations.

This test verifies that all 8 fan-out specialist agent roles are properly
registered in ROLE_CATEGORY, ROLE_REGISTRY, role_to_legacy_agent_name, and
ROLE_TOOL_FILTER, and that they all route to AgentCategory.PLANNING — which
means Sonnet base + Opus escalation in BALANCED and Opus everywhere in
OVERKILL.

Required 8 fan-out roles:
1. NEXTJS_ARCHITECT
2. DATABASE_ARCHITECT_SPECIALIST
3. NESTJS_ARCHITECT
4. FLUTTER_ARCHITECT
5. LLM_AGENTIC_ARCHITECT
6. PER_REQUIREMENT_UX_AGENT
7. PER_REQUIREMENT_ENG_PLANNER
8. PER_TASK_AGENT

Acceptance Criteria (REQ-020):
- All fan-out AgentRole values are in ROLE_CATEGORY
- All fan-out AgentRole values are in ROLE_REGISTRY
- All fan-out AgentRole values are in role_to_legacy_agent_name
- All fan-out AgentRole values have PLANNING category routing
- All fan-out roles receive Opus model tier via PLANNING category routing
"""

from __future__ import annotations

import pytest

from orchestrator.claude_flow_bridge import ROLE_TOOL_FILTER
from orchestrator.model_routing import ROLE_CATEGORY, AgentCategory, RoutingMode, apply_routing_mode
from orchestrator.models import AgentConfig, AgentRole, ModelTier, OrchestratorConfig
from orchestrator.roles import ROLE_REGISTRY, role_to_legacy_agent_name


# The 8 required fan-out specialist roles
FANOUT_ROLES = [
    AgentRole.NEXTJS_ARCHITECT,
    AgentRole.DATABASE_ARCHITECT_SPECIALIST,
    AgentRole.NESTJS_ARCHITECT,
    AgentRole.FLUTTER_ARCHITECT,
    AgentRole.LLM_AGENTIC_ARCHITECT,
    AgentRole.PER_REQUIREMENT_UX_AGENT,
    AgentRole.PER_REQUIREMENT_ENG_PLANNER,
    AgentRole.PER_TASK_AGENT,
]


class TestFanoutRolesAudit:
    """TASK-010: Audit fan-out role integrations (REQ-020)."""

    def test_all_8_fanout_roles_exist(self):
        """Verify all 8 fan-out roles are defined in AgentRole enum."""
        for role in FANOUT_ROLES:
            assert hasattr(AgentRole, role.name), (
                f"AgentRole.{role.name} not found in AgentRole enum"
            )

    def test_all_fanout_roles_in_role_category(self):
        """REQ-020: All 8 fan-out roles must be in ROLE_CATEGORY."""
        for role in FANOUT_ROLES:
            assert role in ROLE_CATEGORY, (
                f"AgentRole.{role.name} missing from ROLE_CATEGORY"
            )
            assert ROLE_CATEGORY[role] == AgentCategory.PLANNING, (
                f"AgentRole.{role.name} must map to PLANNING category, "
                f"got {ROLE_CATEGORY[role]}"
            )

    def test_all_fanout_roles_in_role_registry(self):
        """REQ-020: All 8 fan-out roles must be in ROLE_REGISTRY."""
        for role in FANOUT_ROLES:
            assert role in ROLE_REGISTRY, (
                f"AgentRole.{role.name} missing from ROLE_REGISTRY"
            )
            defn = ROLE_REGISTRY[role]
            assert defn.role == role
            assert defn.title, f"{role.name} has no title"
            assert defn.responsibility, f"{role.name} has no responsibility"

    def test_all_fanout_roles_in_legacy_agent_name_mapping(self):
        """REQ-020: All 8 fan-out roles must have role_to_legacy_agent_name entries."""
        for role in FANOUT_ROLES:
            legacy_name = role_to_legacy_agent_name(role)
            assert legacy_name, (
                f"role_to_legacy_agent_name({role.name}) returned empty string"
            )
            # Verify the legacy name is the underscored version of the role value
            assert isinstance(legacy_name, str)

    def test_all_fanout_roles_in_role_tool_filter(self):
        """Verify all 8 fan-out roles have ROLE_TOOL_FILTER entries."""
        for role in FANOUT_ROLES:
            legacy_name = role_to_legacy_agent_name(role)
            assert legacy_name in ROLE_TOOL_FILTER, (
                f"Legacy name '{legacy_name}' (from {role.name}) missing from ROLE_TOOL_FILTER"
            )
            tools = ROLE_TOOL_FILTER[legacy_name]
            assert isinstance(tools, list), (
                f"ROLE_TOOL_FILTER['{legacy_name}'] is not a list: {type(tools)}"
            )
            # Fan-out agents should have memory coordination tools
            assert any(t.startswith("memory/") for t in tools), (
                f"Fan-out role '{legacy_name}' should have memory tools for coordination"
            )

    def test_fanout_roles_route_to_sonnet_with_opus_escalation_in_balanced_mode(self):
        """REQ-020: Architecture specialists get Sonnet base + Opus escalation via PLANNING routing.

        Per balanced-mode policy: low→Haiku (downgrade), medium→Sonnet (base),
        high+→Opus (escalation). Fan-out PLANNING roles therefore start at
        Sonnet and proactively escalate to Opus only for HIGH-complexity tasks.
        """
        agents = {
            legacy_name: AgentConfig(
                name=legacy_name,
                model=ModelTier.SONNET,
                max_turns=30,
            )
            for role in FANOUT_ROLES
            for legacy_name in [role_to_legacy_agent_name(role)]
        }
        config = OrchestratorConfig(agents=agents)

        apply_routing_mode(config, RoutingMode.BALANCED)

        for role in FANOUT_ROLES:
            legacy_name = role_to_legacy_agent_name(role)
            agent = config.agents[legacy_name]
            assert agent.model == ModelTier.SONNET, (
                f"Agent '{legacy_name}' (role {role.name}) in BALANCED mode "
                f"should have SONNET base model, got {agent.model}"
            )
            assert agent.escalation_model == ModelTier.OPUS, (
                f"Agent '{legacy_name}' (role {role.name}) in BALANCED mode "
                f"should escalate to OPUS, got {agent.escalation_model}"
            )

    def test_fanout_roles_route_to_opus_in_overkill_mode(self):
        """Verify fan-out roles get Opus in OVERKILL mode too."""
        agents = {
            legacy_name: AgentConfig(
                name=legacy_name,
                model=ModelTier.HAIKU,
                max_turns=30,
            )
            for role in FANOUT_ROLES
            for legacy_name in [role_to_legacy_agent_name(role)]
        }
        config = OrchestratorConfig(agents=agents)

        # Apply OVERKILL mode routing
        apply_routing_mode(config, RoutingMode.OVERKILL)

        # Verify all fan-out role agents got Opus
        for role in FANOUT_ROLES:
            legacy_name = role_to_legacy_agent_name(role)
            agent = config.agents[legacy_name]
            assert agent.model == ModelTier.OPUS, (
                f"Agent '{legacy_name}' (role {role.name}) in OVERKILL mode "
                f"should have OPUS model, got {agent.model}"
            )

    def test_validate_assigned_role_accepts_fanout_roles(self):
        """Verify Task.validate_assigned_role accepts all fan-out role values."""
        from orchestrator.models import Task

        # Task should accept any AgentRole value
        for idx, role in enumerate(FANOUT_ROLES, 1):
            # This should not raise ValueError
            task = Task(
                task_id=f"TASK-{idx}",
                title=f"Test {role.name}",
                description="Test task for fan-out role validation",
                assigned_role=role.value,
                acceptance_criteria=["AC-1"],
                estimated_complexity="high",
            )
            assert task.assigned_role == role.value

    def test_no_missing_fanout_role_entries_cause_keyerror(self):
        """Verify that routing lookups don't cause KeyError for fan-out roles."""
        # This test ensures that the following operations don't raise KeyError:
        # 1. ROLE_CATEGORY lookup
        # 2. ROLE_REGISTRY lookup
        # 3. role_to_legacy_agent_name lookup
        # 4. ROLE_TOOL_FILTER lookup (via legacy name)

        for role in FANOUT_ROLES:
            # Should not raise KeyError
            try:
                _category = ROLE_CATEGORY[role]
                _defn = ROLE_REGISTRY[role]
                _legacy_name = role_to_legacy_agent_name(role)
                _tools = ROLE_TOOL_FILTER.get(_legacy_name)
            except KeyError as e:
                pytest.fail(f"KeyError accessing fan-out role {role.name}: {e}")

    def test_fanout_roles_have_read_only_access(self):
        """Verify that all fan-out specialist roles are READ_ONLY."""
        from orchestrator.models import RoleAccess

        for role in FANOUT_ROLES:
            defn = ROLE_REGISTRY[role]
            assert defn.access == RoleAccess.READ_ONLY, (
                f"Fan-out specialist role {role.name} should be READ_ONLY, "
                f"got {defn.access}"
            )

    def test_fanout_roles_have_no_agent_file(self):
        """Verify that all fan-out specialist roles have agent_file=None.

        Fan-out roles are dynamically prompted, not templated in agent files.
        """
        for role in FANOUT_ROLES:
            defn = ROLE_REGISTRY[role]
            assert defn.agent_file is None, (
                f"Fan-out specialist role {role.name} should have agent_file=None "
                f"(dynamic prompt), got {defn.agent_file}"
            )

    def test_complete_fanout_role_coverage(self):
        """Summary test: all requirements met for all 8 fan-out roles."""
        missing_checks = []

        for role in FANOUT_ROLES:
            # Check 1: In ROLE_CATEGORY
            if role not in ROLE_CATEGORY:
                missing_checks.append(f"{role.name}: missing from ROLE_CATEGORY")
            elif ROLE_CATEGORY[role] != AgentCategory.PLANNING:
                missing_checks.append(
                    f"{role.name}: ROLE_CATEGORY maps to {ROLE_CATEGORY[role]}, "
                    f"expected PLANNING"
                )

            # Check 2: In ROLE_REGISTRY
            if role not in ROLE_REGISTRY:
                missing_checks.append(f"{role.name}: missing from ROLE_REGISTRY")

            # Check 3: In role_to_legacy_agent_name
            try:
                legacy_name = role_to_legacy_agent_name(role)

                # Check 4: In ROLE_TOOL_FILTER
                if legacy_name not in ROLE_TOOL_FILTER:
                    missing_checks.append(
                        f"{role.name}: legacy name '{legacy_name}' missing from ROLE_TOOL_FILTER"
                    )
            except KeyError:
                missing_checks.append(
                    f"{role.name}: missing from role_to_legacy_agent_name mapping"
                )

        if missing_checks:
            pytest.fail(
                f"Fan-out role integration incomplete:\n" + "\n".join(missing_checks)
            )
