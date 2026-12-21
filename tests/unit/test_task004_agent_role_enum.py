"""Unit tests for TASK-004: AgentRole enum extension with 8 new fan-out specialist roles."""

import pytest
from orchestrator.models import AgentRole


class TestNewAgentRoles:
    """Test the 8 newly added AgentRole enum values."""

    def test_nextjs_architect_exists(self):
        """Test NEXTJS_ARCHITECT role is added and valid."""
        assert hasattr(AgentRole, "NEXTJS_ARCHITECT")
        assert AgentRole.NEXTJS_ARCHITECT.value == "nextjs_architect"

    def test_database_architect_specialist_exists(self):
        """Test DATABASE_ARCHITECT_SPECIALIST role is added and valid."""
        assert hasattr(AgentRole, "DATABASE_ARCHITECT_SPECIALIST")
        assert AgentRole.DATABASE_ARCHITECT_SPECIALIST.value == "database_architect_specialist"

    def test_nestjs_architect_exists(self):
        """Test NESTJS_ARCHITECT role is added and valid."""
        assert hasattr(AgentRole, "NESTJS_ARCHITECT")
        assert AgentRole.NESTJS_ARCHITECT.value == "nestjs_architect"

    def test_flutter_architect_exists(self):
        """Test FLUTTER_ARCHITECT role is added and valid."""
        assert hasattr(AgentRole, "FLUTTER_ARCHITECT")
        assert AgentRole.FLUTTER_ARCHITECT.value == "flutter_architect"

    def test_llm_agentic_architect_exists(self):
        """Test LLM_AGENTIC_ARCHITECT role is added and valid."""
        assert hasattr(AgentRole, "LLM_AGENTIC_ARCHITECT")
        assert AgentRole.LLM_AGENTIC_ARCHITECT.value == "llm_agentic_architect"

    def test_per_requirement_ux_agent_exists(self):
        """Test PER_REQUIREMENT_UX_AGENT role is added and valid."""
        assert hasattr(AgentRole, "PER_REQUIREMENT_UX_AGENT")
        assert AgentRole.PER_REQUIREMENT_UX_AGENT.value == "per_requirement_ux_agent"

    def test_per_requirement_eng_planner_exists(self):
        """Test PER_REQUIREMENT_ENG_PLANNER role is added and valid."""
        assert hasattr(AgentRole, "PER_REQUIREMENT_ENG_PLANNER")
        assert AgentRole.PER_REQUIREMENT_ENG_PLANNER.value == "per_requirement_eng_planner"

    def test_per_task_agent_exists(self):
        """Test PER_TASK_AGENT role is added and valid."""
        assert hasattr(AgentRole, "PER_TASK_AGENT")
        assert AgentRole.PER_TASK_AGENT.value == "per_task_agent"

    def test_all_8_new_roles_are_lowercase_snake_case(self):
        """Test all 8 new roles have lowercase snake_case string values."""
        new_roles = [
            AgentRole.NEXTJS_ARCHITECT,
            AgentRole.DATABASE_ARCHITECT_SPECIALIST,
            AgentRole.NESTJS_ARCHITECT,
            AgentRole.FLUTTER_ARCHITECT,
            AgentRole.LLM_AGENTIC_ARCHITECT,
            AgentRole.PER_REQUIREMENT_UX_AGENT,
            AgentRole.PER_REQUIREMENT_ENG_PLANNER,
            AgentRole.PER_TASK_AGENT,
        ]
        for role in new_roles:
            # Verify lowercase
            assert role.value == role.value.lower(), f"{role.value} is not lowercase"
            # Verify snake_case (no spaces, hyphens, or mixed case)
            assert role.value.replace("_", "").isalnum(), f"{role.value} contains invalid characters"

    def test_enum_instantiation(self):
        """Test that the AgentRole enum can be instantiated with new roles."""
        # Should not raise an error
        agent_role = AgentRole.NEXTJS_ARCHITECT
        assert isinstance(agent_role, AgentRole)
        assert str(agent_role) == "AgentRole.NEXTJS_ARCHITECT"

    def test_stringify_new_roles(self):
        """Test each new role can be stringified to its lowercase name without errors."""
        new_roles = {
            AgentRole.NEXTJS_ARCHITECT: "nextjs_architect",
            AgentRole.DATABASE_ARCHITECT_SPECIALIST: "database_architect_specialist",
            AgentRole.NESTJS_ARCHITECT: "nestjs_architect",
            AgentRole.FLUTTER_ARCHITECT: "flutter_architect",
            AgentRole.LLM_AGENTIC_ARCHITECT: "llm_agentic_architect",
            AgentRole.PER_REQUIREMENT_UX_AGENT: "per_requirement_ux_agent",
            AgentRole.PER_REQUIREMENT_ENG_PLANNER: "per_requirement_eng_planner",
            AgentRole.PER_TASK_AGENT: "per_task_agent",
        }
        for role, expected_value in new_roles.items():
            assert role.value == expected_value
            assert isinstance(role.value, str)
            assert len(role.value) > 0

    def test_existing_roles_still_valid(self):
        """Test that existing AgentRole enum members are unchanged and still valid."""
        existing_roles = [
            AgentRole.PRODUCT_MANAGER,
            AgentRole.SOFTWARE_ARCHITECT,
            AgentRole.PRINCIPAL_ENGINEER,
            AgentRole.TECHNICAL_PROJECT_MANAGER,
            AgentRole.FRONTEND_ENGINEER,
            AgentRole.BACKEND_ENGINEER,
            AgentRole.FLUTTER_ENGINEER,
            AgentRole.DATABASE_ENGINEER,
            AgentRole.CACHING_PERFORMANCE_ENGINEER,
            AgentRole.BACKEND_CODE_REVIEWER,
            AgentRole.FRONTEND_CODE_REVIEWER,
            AgentRole.QA_PLANNER,
            AgentRole.QA_EXECUTOR,
            AgentRole.AUTOMATION_ENGINEER,
            AgentRole.DEVOPS_ENGINEER,
            AgentRole.SECURITY_ENGINEER,
            AgentRole.OBSERVABILITY_ENGINEER,
            AgentRole.DOCUMENTATION_ENGINEER,
            AgentRole.GIT_MANAGER,
            AgentRole.API_CONTRACT_DESIGNER,
            AgentRole.MIGRATION_ENGINEER,
            AgentRole.UX_SPECIFIER,
            AgentRole.DESIGNER,
            AgentRole.TECH_DEBT_ASSESSOR,
            AgentRole.RELEASE_ENGINEER,
            AgentRole.INCIDENT_ANALYST,
            AgentRole.LOAD_TEST_ENGINEER,
            AgentRole.COMPLIANCE_AUDITOR,
            AgentRole.DEPENDENCY_AUDITOR,
            AgentRole.ACCESSIBILITY_AUDITOR,
            AgentRole.INTEGRATION_TEST_ENGINEER,
            AgentRole.LEGAL_ADVISOR,
            AgentRole.USER_BEHAVIOR_PSYCHOLOGIST,
            AgentRole.CICD_SPECIALIST,
            AgentRole.AWS_SPECIALIST,
            AgentRole.AZURE_SPECIALIST,
            AgentRole.GCP_SPECIALIST,
            AgentRole.RUNPOD_SPECIALIST,
            AgentRole.LLM_SPECIALIST,
            AgentRole.AGENTIC_AI_SPECIALIST,
            AgentRole.ML_SPECIALIST,
            AgentRole.MCP_TOOL_DESIGNER,
            AgentRole.MCP_SERVER_ENGINEER,
            AgentRole.MCP_PROTOCOL_REVIEWER,
            AgentRole.MCP_INTEGRATION_TEST_ENGINEER,
            AgentRole.CHATBOT_ENGINEER,
            AgentRole.SOCIAL_MEDIA_INTEGRATION_ENGINEER,
            AgentRole.CHANGE_IMPACT_ANALYZER,
            AgentRole.DATA_ENGINEER,
            AgentRole.RESILIENCE_TESTER,
            AgentRole.FINOPS_ESTIMATOR,
            AgentRole.RUNBOOK_AUTHOR,
            AgentRole.REFACTORING_PLANNER,
            AgentRole.MARKET_RESEARCHER,
            AgentRole.COMPETITOR_RESEARCHER,
            AgentRole.FIELD_SPECIALIST,
            AgentRole.END_USER_SIMULATOR,
            AgentRole.DEEP_RESEARCHER,
            AgentRole.BRAINSTORMER,
            AgentRole.MEDIATOR,
            AgentRole.ENV_SETUP_ENGINEER,
            AgentRole.QA_BROWSER_ENGINEER,
            AgentRole.FIXER,
        ]
        for role in existing_roles:
            # Verify each existing role is still valid and can be accessed
            assert isinstance(role, AgentRole)
            assert isinstance(role.value, str)
            assert len(role.value) > 0

    def test_enum_is_valid_python_class(self):
        """Test that AgentRole is a valid Python Enum class."""
        # Should be able to iterate over all roles
        all_roles = list(AgentRole)
        assert len(all_roles) > 0
        # Total should be previous count + 8 new roles
        # (We're just testing that we can enumerate them)
        assert all(isinstance(role, AgentRole) for role in all_roles)

    def test_new_roles_count(self):
        """Test that exactly 8 new roles were added."""
        new_role_names = {
            "nextjs_architect",
            "database_architect_specialist",
            "nestjs_architect",
            "flutter_architect",
            "llm_agentic_architect",
            "per_requirement_ux_agent",
            "per_requirement_eng_planner",
            "per_task_agent",
        }
        all_role_values = {role.value for role in AgentRole}
        new_roles_found = all_role_values & new_role_names
        assert len(new_roles_found) == 8, f"Expected 8 new roles, found {len(new_roles_found)}: {new_roles_found}"
        assert new_roles_found == new_role_names

    def test_roles_are_strings(self):
        """Test that AgentRole is a string enum (inherits from str)."""
        # Test with one of the new roles
        role = AgentRole.NEXTJS_ARCHITECT
        # Should be string-like
        assert isinstance(role, str)
        # Can be used in string operations
        assert role in ("nextjs_architect", "other_role")
        assert "architect" in role


class TestAgentRoleEnumComprehensive:
    """Comprehensive tests for the AgentRole enum after extension."""

    def test_no_duplicate_values(self):
        """Test that there are no duplicate values in the enum."""
        values = [role.value for role in AgentRole]
        assert len(values) == len(set(values)), f"Duplicate values found in AgentRole enum"

    def test_all_role_values_are_strings(self):
        """Test that all role values are strings."""
        for role in AgentRole:
            assert isinstance(role.value, str), f"{role.name} value is not a string"

    def test_new_roles_accessible_by_value(self):
        """Test that new roles can be accessed by their string value."""
        new_role_values = [
            "nextjs_architect",
            "database_architect_specialist",
            "nestjs_architect",
            "flutter_architect",
            "llm_agentic_architect",
            "per_requirement_ux_agent",
            "per_requirement_eng_planner",
            "per_task_agent",
        ]
        for value in new_role_values:
            # Should be able to find role by value
            found_role = None
            for role in AgentRole:
                if role.value == value:
                    found_role = role
                    break
            assert found_role is not None, f"Could not find role with value '{value}'"

    def test_enum_comparison(self):
        """Test that enum values can be compared correctly."""
        assert AgentRole.NEXTJS_ARCHITECT == AgentRole.NEXTJS_ARCHITECT
        assert AgentRole.NEXTJS_ARCHITECT != AgentRole.DATABASE_ARCHITECT_SPECIALIST
        assert AgentRole.NEXTJS_ARCHITECT.value == "nextjs_architect"

    def test_enum_in_validation_context(self):
        """Test that the new roles would be valid in a validation context."""
        # This simulates the validate_assigned_role validator in Task model
        valid_roles = {role.value for role in AgentRole}
        new_role_values = {
            "nextjs_architect",
            "database_architect_specialist",
            "nestjs_architect",
            "flutter_architect",
            "llm_agentic_architect",
            "per_requirement_ux_agent",
            "per_requirement_eng_planner",
            "per_task_agent",
        }
        for role_value in new_role_values:
            assert role_value in valid_roles, f"Role '{role_value}' should be in valid_roles"
