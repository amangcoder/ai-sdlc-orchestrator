#!/usr/bin/env python3
"""Comprehensive audit of MCP tool integrations for 8 fan-out roles.

Verifies:
1. All 8 fan-out roles present in AgentRole enum (models.py)
2. All 8 roles in ROLE_TOOL_FILTER (claude_flow_bridge.py)
3. All 8 roles in ROLE_REGISTRY (roles.py)
4. All 8 roles in ROLE_CATEGORY (model_routing.py)
5. All 8 prompt builders exist (phases.py)
"""

import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).parent / "src"))

from orchestrator.models import AgentRole
from orchestrator.claude_flow_bridge import ROLE_TOOL_FILTER
from orchestrator.model_routing import ROLE_CATEGORY, AgentCategory
from orchestrator.roles import ROLE_REGISTRY, role_to_legacy_agent_name
from orchestrator import phases

# The 8 required fan-out roles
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

PROMPT_BUILDERS = [
    "build_nextjs_architect_prompt",
    "build_database_architect_specialist_prompt",
    "build_nestjs_architect_prompt",
    "build_flutter_architect_prompt",
    "build_llm_agentic_architect_prompt",
    "build_per_requirement_ux_agent_prompt",
    "build_per_requirement_eng_planner_prompt",
    "build_per_task_agent_prompt",
]

def test_agentrolee_enum():
    """Test: All 8 roles in AgentRole enum."""
    print("\n1. Testing AgentRole enum...")
    for role in FANOUT_ROLES:
        assert hasattr(AgentRole, role.name), f"Missing: AgentRole.{role.name}"
        assert role.value in {r.value for r in AgentRole}, f"Missing value: {role.value}"
    print("   ✓ All 8 roles in AgentRole enum")

def test_role_tool_filter():
    """Test: All 8 roles in ROLE_TOOL_FILTER."""
    print("\n2. Testing ROLE_TOOL_FILTER...")
    for role in FANOUT_ROLES:
        legacy_name = role_to_legacy_agent_name(role)
        assert legacy_name in ROLE_TOOL_FILTER, f"Missing: {legacy_name} in ROLE_TOOL_FILTER"
        tools = ROLE_TOOL_FILTER[legacy_name]
        assert isinstance(tools, list), f"ROLE_TOOL_FILTER[{legacy_name}] is not a list"
        assert len(tools) > 0, f"ROLE_TOOL_FILTER[{legacy_name}] is empty"
        # Check for memory tools
        assert any(t.startswith("memory/") for t in tools), f"No memory tools for {legacy_name}"
        print(f"   ✓ {legacy_name}: {tools}")

def test_role_registry():
    """Test: All 8 roles in ROLE_REGISTRY."""
    print("\n3. Testing ROLE_REGISTRY...")
    for role in FANOUT_ROLES:
        assert role in ROLE_REGISTRY, f"Missing: {role.name} in ROLE_REGISTRY"
        defn = ROLE_REGISTRY[role]
        assert defn.role == role
        assert defn.title, f"{role.name} has no title"
        assert defn.responsibility, f"{role.name} has no responsibility"
        print(f"   ✓ {role.name}: {defn.title}")

def test_role_category():
    """Test: All 8 roles in ROLE_CATEGORY with PLANNING category."""
    print("\n4. Testing ROLE_CATEGORY...")
    for role in FANOUT_ROLES:
        assert role in ROLE_CATEGORY, f"Missing: {role.name} in ROLE_CATEGORY"
        category = ROLE_CATEGORY[role]
        assert category == AgentCategory.PLANNING, \
            f"{role.name} maps to {category}, expected PLANNING"
        print(f"   ✓ {role.name}: {category}")

def test_prompt_builders():
    """Test: All 8 prompt builders exist in phases module."""
    print("\n5. Testing prompt builders...")
    for builder_name in PROMPT_BUILDERS:
        assert hasattr(phases, builder_name), f"Missing: {builder_name} in phases.py"
        builder_func = getattr(phases, builder_name)
        assert callable(builder_func), f"{builder_name} is not callable"
        print(f"   ✓ {builder_name}")

def main():
    """Run all tests."""
    print("=" * 80)
    print("COMPREHENSIVE AUDIT: MCP Tool Integrations for 8 Fan-Out Roles")
    print("=" * 80)

    try:
        test_agentrolee_enum()
        test_role_tool_filter()
        test_role_registry()
        test_role_category()
        test_prompt_builders()

        print("\n" + "=" * 80)
        print("✓ ALL AUDITS PASSED")
        print("=" * 80)
        print("\nSummary:")
        print(f"  • AgentRole enum: 8/8 fan-out roles")
        print(f"  • ROLE_TOOL_FILTER: 8/8 fan-out roles with memory tools")
        print(f"  • ROLE_REGISTRY: 8/8 fan-out roles with definitions")
        print(f"  • ROLE_CATEGORY: 8/8 fan-out roles → PLANNING category")
        print(f"  • Prompt builders: 8/8 prompt builders exist")
        return 0
    except AssertionError as e:
        print(f"\n✗ AUDIT FAILED: {e}")
        return 1
    except Exception as e:
        print(f"\n✗ ERROR: {e}")
        import traceback
        traceback.print_exc()
        return 1

if __name__ == "__main__":
    sys.exit(main())
