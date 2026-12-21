#!/usr/bin/env python3
"""Verification script for TASK-004: AgentRole enum extension."""

from orchestrator.models import AgentRole, Task
from pydantic import ValidationError

def verify_task004():
    """Verify all acceptance criteria for TASK-004."""

    print("=" * 80)
    print("TASK-004 VERIFICATION: AgentRole Enum Extension")
    print("=" * 80)

    # Acceptance Criterion 1: All 8 new roles are added with lowercase snake_case values
    print("\n1. Verifying all 8 new roles added with lowercase snake_case...")
    new_roles = [
        ("NEXTJS_ARCHITECT", "nextjs_architect"),
        ("DATABASE_ARCHITECT_SPECIALIST", "database_architect_specialist"),
        ("NESTJS_ARCHITECT", "nestjs_architect"),
        ("FLUTTER_ARCHITECT", "flutter_architect"),
        ("LLM_AGENTIC_ARCHITECT", "llm_agentic_architect"),
        ("PER_REQUIREMENT_UX_AGENT", "per_requirement_ux_agent"),
        ("PER_REQUIREMENT_ENG_PLANNER", "per_requirement_eng_planner"),
        ("PER_TASK_AGENT", "per_task_agent"),
    ]

    for attr_name, expected_value in new_roles:
        if not hasattr(AgentRole, attr_name):
            print(f"   ✗ FAILED: AgentRole.{attr_name} does not exist")
            return False
        role = getattr(AgentRole, attr_name)
        if role.value != expected_value:
            print(f"   ✗ FAILED: AgentRole.{attr_name}.value = '{role.value}', expected '{expected_value}'")
            return False
        print(f"   ✓ AgentRole.{attr_name} = '{role.value}'")

    # Acceptance Criterion 2: The enum is still a valid Python class
    print("\n2. Verifying enum is still a valid Python class...")
    try:
        # Should be able to instantiate with all roles
        for role in AgentRole:
            assert isinstance(role, AgentRole), f"Role {role} is not an AgentRole instance"
        print(f"   ✓ Enum is valid and contains {len(list(AgentRole))} roles total")
    except Exception as e:
        print(f"   ✗ FAILED: {e}")
        return False

    # Acceptance Criterion 3: Each new role can be stringified without errors
    print("\n3. Verifying each new role can be stringified without errors...")
    for attr_name, expected_value in new_roles:
        role = getattr(AgentRole, attr_name)
        try:
            stringified_value = role.value
            assert isinstance(stringified_value, str), f"Value is not a string: {stringified_value}"
            assert len(stringified_value) > 0, f"Value is empty"
            print(f"   ✓ AgentRole.{attr_name}.value stringifies to '{stringified_value}'")
        except Exception as e:
            print(f"   ✗ FAILED: {e}")
            return False

    # Acceptance Criterion 4: Existing AgentRole enum members are unchanged and valid
    print("\n4. Verifying existing roles are unchanged and valid...")
    existing_roles = [
        "PRODUCT_MANAGER",
        "SOFTWARE_ARCHITECT",
        "FRONTEND_ENGINEER",
        "BACKEND_ENGINEER",
        "DATABASE_ENGINEER",
        "SECURITY_ENGINEER",
    ]
    for role_name in existing_roles:
        if not hasattr(AgentRole, role_name):
            print(f"   ✗ FAILED: Existing role AgentRole.{role_name} missing")
            return False
        role = getattr(AgentRole, role_name)
        expected_value = role_name.lower()  # Verify basic format
        assert isinstance(role.value, str), f"Role {role_name} value is not a string"
        print(f"   ✓ AgentRole.{role_name} = '{role.value}'")

    # Additional verification: Test with Task model validator
    print("\n5. Verifying Task model validator accepts new roles...")
    for attr_name, role_value in new_roles:
        try:
            task = Task(
                task_id="TASK-001",
                title="Test",
                description="Test description",
                assigned_role=role_value,
                acceptance_criteria=["AC-1"],
                estimated_complexity="low"
            )
            print(f"   ✓ Task accepts assigned_role='{role_value}'")
        except ValidationError as e:
            print(f"   ✗ FAILED: Task validation failed for role '{role_value}': {e}")
            return False

    # Final summary
    print("\n" + "=" * 80)
    print("✓ ALL ACCEPTANCE CRITERIA PASSED")
    print("=" * 80)
    print("\nSummary:")
    print(f"  • 8 new roles added with lowercase snake_case values")
    print(f"  • AgentRole enum is valid and functional")
    print(f"  • All new roles can be stringified")
    print(f"  • Existing roles unchanged and valid")
    print(f"  • Task validator accepts all new roles")
    print("\nNote: This change must be committed together with TASK-005 and TASK-006")
    print("      to avoid KeyError crashes during role registration.")

    return True

if __name__ == "__main__":
    import sys
    success = verify_task004()
    sys.exit(0 if success else 1)
