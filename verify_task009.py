#!/usr/bin/env python3
"""Quick verification script for TASK-009: MCP tool integration completeness.

Validates all 8 fan-out roles across all integration points without running pytest.
Exit code: 0 = all checks passed, non-zero = failure.
"""

import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent / "src"))

def main():
    """Run all verification checks."""
    checks_passed = 0
    checks_total = 0

    print("\n" + "=" * 80)
    print("TASK-009: MCP Tool Integration Verification")
    print("=" * 80)

    # Import after adding to path
    from orchestrator.models import AgentRole
    from orchestrator.claude_flow_bridge import ROLE_TOOL_FILTER
    from orchestrator.model_routing import ROLE_CATEGORY, AgentCategory
    from orchestrator.roles import ROLE_REGISTRY, role_to_legacy_agent_name
    from orchestrator import phases

    # Define the 8 fan-out roles
    fanout_roles = [
        AgentRole.NEXTJS_ARCHITECT,
        AgentRole.DATABASE_ARCHITECT_SPECIALIST,
        AgentRole.NESTJS_ARCHITECT,
        AgentRole.FLUTTER_ARCHITECT,
        AgentRole.LLM_AGENTIC_ARCHITECT,
        AgentRole.PER_REQUIREMENT_UX_AGENT,
        AgentRole.PER_REQUIREMENT_ENG_PLANNER,
        AgentRole.PER_TASK_AGENT,
    ]

    prompt_builders = [
        "build_nextjs_architect_prompt",
        "build_database_architect_specialist_prompt",
        "build_nestjs_architect_prompt",
        "build_flutter_architect_prompt",
        "build_llm_agentic_architect_prompt",
        "build_per_requirement_ux_agent_prompt",
        "build_per_requirement_eng_planner_prompt",
        "build_per_task_agent_prompt",
    ]

    # Check 1: All roles in AgentRole enum
    print("\n✓ Check 1: AgentRole enum completeness")
    checks_total += 1
    try:
        for role in fanout_roles:
            assert isinstance(role, AgentRole), f"Not an AgentRole: {role}"
            assert role.value, f"Empty value for {role.name}"
        print(f"  PASSED: All 8 roles in AgentRole enum")
        checks_passed += 1
    except AssertionError as e:
        print(f"  FAILED: {e}")

    # Check 2: All roles in ROLE_TOOL_FILTER
    print("\n✓ Check 2: ROLE_TOOL_FILTER completeness")
    checks_total += 1
    try:
        for role in fanout_roles:
            legacy_name = role.value
            assert legacy_name in ROLE_TOOL_FILTER, f"Missing {legacy_name}"
            tools = ROLE_TOOL_FILTER[legacy_name]
            assert isinstance(tools, list), f"Not a list: {type(tools)}"
            assert "memory/store" in tools, f"Missing memory/store for {legacy_name}"
            assert "memory/search" in tools, f"Missing memory/search for {legacy_name}"
            assert "memory/list" in tools, f"Missing memory/list for {legacy_name}"
        print(f"  PASSED: All 8 roles in ROLE_TOOL_FILTER with correct tools")
        checks_passed += 1
    except AssertionError as e:
        print(f"  FAILED: {e}")

    # Check 3: All roles in ROLE_REGISTRY
    print("\n✓ Check 3: ROLE_REGISTRY completeness")
    checks_total += 1
    try:
        for role in fanout_roles:
            assert role in ROLE_REGISTRY, f"Missing {role.name}"
            defn = ROLE_REGISTRY[role]
            assert defn.role == role
            assert defn.title, f"No title for {role.name}"
            assert defn.responsibility, f"No responsibility for {role.name}"
            assert defn.access.value == "read_only", f"Wrong access for {role.name}"
            assert defn.agent_file is None, f"Should have None agent_file for {role.name}"
        print(f"  PASSED: All 8 roles in ROLE_REGISTRY with complete definitions")
        checks_passed += 1
    except AssertionError as e:
        print(f"  FAILED: {e}")

    # Check 4: All roles in ROLE_CATEGORY
    print("\n✓ Check 4: ROLE_CATEGORY completeness")
    checks_total += 1
    try:
        for role in fanout_roles:
            assert role in ROLE_CATEGORY, f"Missing {role.name}"
            category = ROLE_CATEGORY[role]
            assert category == AgentCategory.PLANNING, \
                f"Wrong category for {role.name}: {category}"
        print(f"  PASSED: All 8 roles in ROLE_CATEGORY → PLANNING")
        checks_passed += 1
    except AssertionError as e:
        print(f"  FAILED: {e}")

    # Check 5: All roles have legacy names
    print("\n✓ Check 5: role_to_legacy_agent_name mapping")
    checks_total += 1
    try:
        for role in fanout_roles:
            legacy_name = role_to_legacy_agent_name(role)
            assert isinstance(legacy_name, str), f"Not a string: {legacy_name}"
            assert len(legacy_name) > 0, f"Empty legacy name for {role.name}"
        print(f"  PASSED: All 8 roles have legacy name mappings")
        checks_passed += 1
    except (AssertionError, KeyError) as e:
        print(f"  FAILED: {e}")

    # Check 6: All prompt builders exist
    print("\n✓ Check 6: Prompt builders existence")
    checks_total += 1
    try:
        for builder_name in prompt_builders:
            assert hasattr(phases, builder_name), f"Missing {builder_name}"
            builder_func = getattr(phases, builder_name)
            assert callable(builder_func), f"Not callable: {builder_name}"
        print(f"  PASSED: All 8 prompt builders exist and are callable")
        checks_passed += 1
    except AssertionError as e:
        print(f"  FAILED: {e}")

    # Check 7: All roles in PROMPT_BUILDERS
    print("\n✓ Check 7: PROMPT_BUILDERS registry")
    checks_total += 1
    try:
        from orchestrator.phases import PROMPT_BUILDERS
        for role in fanout_roles:
            assert role in PROMPT_BUILDERS, f"Missing {role.name}"
            builder_func = PROMPT_BUILDERS[role]
            assert callable(builder_func), f"Not callable: {builder_func}"
        print(f"  PASSED: All 8 roles in PROMPT_BUILDERS")
        checks_passed += 1
    except (AssertionError, ImportError) as e:
        print(f"  FAILED: {e}")

    # Summary
    print("\n" + "=" * 80)
    if checks_passed == checks_total:
        print(f"✓ ALL {checks_total} CHECKS PASSED")
        print("=" * 80)
        print("\nSummary:")
        print(f"  • AgentRole enum: 8/8 fan-out roles ✓")
        print(f"  • ROLE_TOOL_FILTER: 8/8 roles with memory tools ✓")
        print(f"  • ROLE_REGISTRY: 8/8 roles with definitions ✓")
        print(f"  • ROLE_CATEGORY: 8/8 roles → PLANNING ✓")
        print(f"  • role_to_legacy_agent_name: 8/8 roles ✓")
        print(f"  • Prompt builders: 8/8 exist and callable ✓")
        print(f"  • PROMPT_BUILDERS: 8/8 registered ✓")
        print("\nREQ-014: ROLE_TOOL_FILTER includes all 8 roles ✓")
        print("REQ-020: All 8 AgentRole enum values present ✓")
        return 0
    else:
        print(f"✗ {checks_passed}/{checks_total} CHECKS FAILED")
        print("=" * 80)
        return 1


if __name__ == "__main__":
    sys.exit(main())
