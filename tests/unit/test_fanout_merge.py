"""Unit tests for src/orchestrator/fanout/merge.py.

Covers all four merge functions, tech-decision conflict resolution,
validation, merge_metadata injection, and edge cases.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from orchestrator.fanout.merge import (
    DOMAIN_AUTHORITY,
    MergeValidationError,
    _build_merge_metadata,
    _classify_domain,
    _merge_testing_strategies,
    _strip_internal_keys,
    _topo_sort_phases,
    merge_architecture_artifacts,
    merge_engineering_plan_artifacts,
    merge_task_breakdown_artifacts,
    merge_ux_artifacts,
    resolve_tech_decision_conflicts,
    validate_merged_artifact,
)


# ===================================================================
# Helpers / fixtures
# ===================================================================

ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _make_component(name: str, responsibility: str = "Does stuff") -> dict:
    return {"name": name, "responsibility": responsibility, "interfaces": [], "dependencies": []}


def _make_tech_decision(
    decision: str,
    rationale: str = "Because",
    specialist: str | None = None,
) -> dict:
    d: dict[str, Any] = {
        "decision": decision,
        "rationale": rationale,
        "alternatives_considered": [],
    }
    if specialist:
        d["_source_specialist"] = specialist
    return d


def _make_data_flow(from_: str = "A", to: str = "B") -> dict:
    return {"from": from_, "to": to, "data": "some data", "trigger": "on_event"}


def _make_arch_sub(
    specialist: str,
    components: list[dict] | None = None,
    tech_decisions: list[dict] | None = None,
    data_flow: list[dict] | None = None,
    constraints: list[str] | None = None,
    directory_structure: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "_source_specialist": specialist,
        "components": components or [_make_component(f"Comp_{specialist}")],
        "tech_decisions": tech_decisions or [_make_tech_decision(f"Use {specialist} approach")],
        "data_flow": data_flow or [_make_data_flow(specialist, "downstream")],
        "constraints": constraints or [],
        "directory_structure": directory_structure or [],
    }


def _make_flow(
    flow_id: str = "FLOW-001",
    name: str = "Login",
) -> dict:
    return {
        "id": flow_id,
        "name": name,
        "entry_point": "/login",
        "requirements": [],
        "steps": [{"step": 1, "action": "Enter creds", "ui_response": "Show form"}],
        "alternate_flows": [],
    }


def _make_ux_component(name: str = "Header") -> dict:
    return {
        "name": name,
        "type": "container",
        "responsibility": "Top-level layout",
        "states": {},
        "children": [],
    }


def _make_task(
    task_id: str,
    title: str = "A task",
    deps: list[str] | None = None,
) -> dict:
    return {
        "task_id": task_id,
        "title": title,
        "description": "Detailed description of the task to implement properly",
        "assigned_role": "backend_engineer",
        "dependencies": deps or [],
        "acceptance_criteria": ["It works"],
        "files_to_modify": [],
        "estimated_complexity": "low",
    }


def _make_eng_phase(
    phase: str, tasks: list[str] | None = None, deps: list[str] | None = None,
) -> dict:
    return {
        "phase": phase,
        "description": f"Do {phase}",
        "tasks": tasks or [],
        "dependencies": deps or [],
    }


# ===================================================================
# _build_merge_metadata
# ===================================================================


class TestBuildMergeMetadata:
    def test_includes_source_specialists(self):
        meta = _build_merge_metadata(["arch_a", "arch_b"])
        assert meta["source_specialists"] == ["arch_a", "arch_b"]

    def test_includes_iso_timestamp(self):
        meta = _build_merge_metadata(["x"])
        assert ISO_RE.match(meta["merge_timestamp"])

    def test_deduplicates_specialists(self):
        meta = _build_merge_metadata(["a", "a", "b"])
        assert meta["source_specialists"] == ["a", "b"]

    def test_extra_fields(self):
        meta = _build_merge_metadata(["x"], extra={"conflicts_resolved": 3})
        assert meta["conflicts_resolved"] == 3


# ===================================================================
# _classify_domain
# ===================================================================


class TestClassifyDomain:
    def test_database_keywords(self):
        assert _classify_domain("Use PostgreSQL for data-layer") == "database_architect_specialist"

    def test_frontend_keywords(self):
        assert _classify_domain("React SSR for frontend") == "nextjs_architect"

    def test_backend_keywords(self):
        assert _classify_domain("NestJS dependency injection") == "nestjs_architect"

    def test_mobile_keywords(self):
        assert _classify_domain("Flutter widget tree") == "flutter_architect"

    def test_llm_keywords(self):
        assert _classify_domain("Use RAG for embeddings") == "llm_agentic_architect"

    def test_unknown_returns_none(self):
        assert _classify_domain("Generic concern with no domain match") is None

    def test_case_insensitive(self):
        assert _classify_domain("DATABASE SCHEMA migration") == "database_architect_specialist"


# ===================================================================
# resolve_tech_decision_conflicts
# ===================================================================


class TestResolveTechDecisionConflicts:
    def test_empty_input(self):
        assert resolve_tech_decision_conflicts([]) == []

    def test_no_conflicts_single(self):
        decisions = [_make_tech_decision("Use REST APIs")]
        result = resolve_tech_decision_conflicts(decisions)
        assert len(result) == 1
        assert result[0]["decision"] == "Use REST APIs"

    def test_no_conflicts_distinct_decisions(self):
        decisions = [
            _make_tech_decision("Use REST APIs"),
            _make_tech_decision("Use PostgreSQL for storage"),
        ]
        result = resolve_tech_decision_conflicts(decisions)
        assert len(result) == 2

    def test_conflict_resolved_by_domain_authority(self):
        decisions = [
            _make_tech_decision(
                "Database schema indexing strategy",
                rationale="Use B-tree",
                specialist="nextjs_architect",
            ),
            _make_tech_decision(
                "Database schema indexing strategy",
                rationale="Use GIN indexes",
                specialist="database_architect_specialist",
            ),
        ]
        result = resolve_tech_decision_conflicts(decisions)
        assert len(result) == 1
        # Database architect should win on database concerns
        assert result[0]["rationale"] == "Use GIN indexes"

    def test_conflict_resolved_by_first_encountered_when_no_authority(self):
        decisions = [
            _make_tech_decision(
                "Generic unclassifiable concern xyz",
                rationale="Option A",
                specialist="specialist_a",
            ),
            _make_tech_decision(
                "Generic unclassifiable concern xyz",
                rationale="Option B",
                specialist="specialist_b",
            ),
        ]
        result = resolve_tech_decision_conflicts(decisions)
        assert len(result) == 1
        assert result[0]["rationale"] == "Option A"

    def test_internal_keys_stripped(self):
        decisions = [
            _make_tech_decision("Use REST", specialist="nestjs_architect"),
        ]
        result = resolve_tech_decision_conflicts(decisions)
        assert all(not k.startswith("_") for k in result[0])

    def test_frontend_authority_wins_on_ui_concern(self):
        decisions = [
            _make_tech_decision(
                "CSS styling approach for frontend components",
                rationale="Tailwind",
                specialist="nextjs_architect",
            ),
            _make_tech_decision(
                "CSS styling approach for frontend components",
                rationale="Styled components",
                specialist="nestjs_architect",
            ),
        ]
        result = resolve_tech_decision_conflicts(decisions)
        assert len(result) == 1
        assert result[0]["rationale"] == "Tailwind"


# ===================================================================
# _strip_internal_keys
# ===================================================================


class TestStripInternalKeys:
    def test_strips_underscore_prefixed(self):
        d = {"decision": "x", "_source_specialist": "a", "_resolved_by": "b"}
        assert _strip_internal_keys(d) == {"decision": "x"}

    def test_empty_dict(self):
        assert _strip_internal_keys({}) == {}

    def test_no_internal_keys(self):
        d = {"a": 1, "b": 2}
        assert _strip_internal_keys(d) == d


# ===================================================================
# validate_merged_artifact
# ===================================================================


class TestValidateMergedArtifact:
    def test_valid_architecture(self):
        artifact = {
            "components": [_make_component("A")],
            "data_flow": [_make_data_flow()],
            "tech_decisions": [_make_tech_decision("Use X")],
            "constraints": [],
            "merge_metadata": _build_merge_metadata(["test"]),
        }
        # Should not raise
        validate_merged_artifact(artifact, "architecture")

    def test_invalid_architecture_raises(self):
        artifact = {
            "components": [],  # min_length=1 violated
            "data_flow": [],
            "tech_decisions": [],
            "constraints": [],
        }
        with pytest.raises(MergeValidationError) as exc_info:
            validate_merged_artifact(artifact, "architecture")
        assert "architecture" in str(exc_info.value)

    def test_unknown_artifact_name_logs_warning(self, caplog):
        validate_merged_artifact({"anything": True}, "nonexistent_type_xyz")
        assert "No Pydantic model" in caplog.text

    def test_merge_metadata_does_not_cause_validation_failure(self):
        """merge_metadata is stripped before validation to avoid extra-field errors."""
        artifact = {
            "components": [_make_component("A")],
            "data_flow": [_make_data_flow()],
            "tech_decisions": [_make_tech_decision("Use X")],
            "constraints": [],
            "merge_metadata": {"source_specialists": ["test"], "merge_timestamp": "2024-01-01"},
        }
        validate_merged_artifact(artifact, "architecture")


# ===================================================================
# merge_architecture_artifacts
# ===================================================================


class TestMergeArchitectureArtifacts:
    def test_empty_raises(self):
        with pytest.raises(ValueError, match="empty"):
            merge_architecture_artifacts([])

    def test_single_artifact_passthrough(self):
        sub = _make_arch_sub("database_architect_specialist")
        result = merge_architecture_artifacts([sub])
        assert len(result["components"]) == 1
        assert "merge_metadata" in result
        assert ISO_RE.match(result["merge_metadata"]["merge_timestamp"])

    def test_components_deduplicated_by_name(self):
        sub1 = _make_arch_sub("a", components=[
            _make_component("AuthService", "Handles auth"),
            _make_component("UserService"),
        ])
        sub2 = _make_arch_sub("b", components=[
            _make_component("AuthService", "Different description"),
            _make_component("PaymentService"),
        ])
        result = merge_architecture_artifacts([sub1, sub2])
        names = [c["name"] for c in result["components"]]
        assert names == ["AuthService", "UserService", "PaymentService"]
        # First occurrence wins
        assert result["components"][0]["responsibility"] == "Handles auth"

    def test_data_flow_concatenated(self):
        sub1 = _make_arch_sub("a", data_flow=[_make_data_flow("X", "Y")])
        sub2 = _make_arch_sub("b", data_flow=[_make_data_flow("P", "Q")])
        result = merge_architecture_artifacts([sub1, sub2])
        assert len(result["data_flow"]) == 2

    def test_constraints_deduplicated(self):
        sub1 = _make_arch_sub("a", constraints=["No SQL injection", "Rate limit APIs"])
        sub2 = _make_arch_sub("b", constraints=["No SQL injection", "Use HTTPS"])
        result = merge_architecture_artifacts([sub1, sub2])
        assert result["constraints"] == ["No SQL injection", "Rate limit APIs", "Use HTTPS"]

    def test_directory_structure_deduplicated(self):
        sub1 = _make_arch_sub("a", directory_structure=["src/a.py", "src/b.py"])
        sub2 = _make_arch_sub("b", directory_structure=["src/b.py", "src/c.py"])
        result = merge_architecture_artifacts([sub1, sub2])
        assert result["directory_structure"] == ["src/a.py", "src/b.py", "src/c.py"]

    def test_merge_metadata_has_all_specialists(self):
        sub1 = _make_arch_sub("nextjs_architect")
        sub2 = _make_arch_sub("database_architect_specialist")
        result = merge_architecture_artifacts([sub1, sub2])
        specialists = result["merge_metadata"]["source_specialists"]
        assert "database_architect_specialist" in specialists
        assert "nextjs_architect" in specialists

    def test_tech_decisions_conflict_resolved(self):
        sub1 = _make_arch_sub(
            "nextjs_architect",
            tech_decisions=[_make_tech_decision(
                "Database ORM choice", "Use Prisma", "nextjs_architect",
            )],
        )
        sub2 = _make_arch_sub(
            "database_architect_specialist",
            tech_decisions=[_make_tech_decision(
                "Database ORM choice", "Use raw SQL with connection pool", "database_architect_specialist",
            )],
        )
        result = merge_architecture_artifacts([sub1, sub2])
        # Database architect should win on database concern
        db_decisions = [d for d in result["tech_decisions"] if "ORM" in d.get("decision", "")]
        assert len(db_decisions) == 1
        assert db_decisions[0]["rationale"] == "Use raw SQL with connection pool"


# ===================================================================
# merge_engineering_plan_artifacts
# ===================================================================


class TestMergeEngineeringPlanArtifacts:
    def test_empty_raises(self):
        with pytest.raises(ValueError, match="empty"):
            merge_engineering_plan_artifacts([])

    def test_single_artifact(self):
        sub = {
            "_source_specialist": "eng_a",
            "strategy": "Build incrementally with tests at each step.",
            "implementation_order": [_make_eng_phase("Phase 0")],
            "risk_areas": [{"area": "Auth", "risk": "Token leak", "mitigation": "Rotate"}],
            "testing_strategy": {"unit": "pytest", "integration": "", "e2e": "", "manual": ""},
        }
        result = merge_engineering_plan_artifacts([sub])
        assert "merge_metadata" in result
        assert len(result["implementation_order"]) == 1

    def test_strategies_concatenated(self):
        sub1 = {
            "_source_specialist": "a",
            "strategy": "First build the database layer carefully.",
            "implementation_order": [_make_eng_phase("Phase 0")],
            "risk_areas": [],
            "testing_strategy": "Use pytest for all tests and integration checks.",
        }
        sub2 = {
            "_source_specialist": "b",
            "strategy": "Then build the API layer on top of the database layer.",
            "implementation_order": [_make_eng_phase("Phase 1")],
            "risk_areas": [],
            "testing_strategy": "Use jest for frontend component testing suite.",
        }
        result = merge_engineering_plan_artifacts([sub1, sub2])
        assert "database layer" in result["strategy"]
        assert "API layer" in result["strategy"]

    def test_risk_areas_deduplicated(self):
        risk = {"area": "Auth", "risk": "Token leak", "mitigation": "Rotate"}
        sub1 = {
            "_source_specialist": "a",
            "strategy": "Build incrementally with tests at each step.",
            "implementation_order": [_make_eng_phase("Phase 0")],
            "risk_areas": [risk],
            "testing_strategy": "Use comprehensive testing at all levels.",
        }
        sub2 = {
            "_source_specialist": "b",
            "strategy": "Build the backend services with proper error handling.",
            "implementation_order": [_make_eng_phase("Phase 1")],
            "risk_areas": [risk, {"area": "Perf", "risk": "Slow queries", "mitigation": "Index"}],
            "testing_strategy": "Use integration tests for API verification.",
        }
        result = merge_engineering_plan_artifacts([sub1, sub2])
        assert len(result["risk_areas"]) == 2

    def test_phases_deduplicated_by_name(self):
        sub1 = {
            "_source_specialist": "a",
            "strategy": "Incremental development with testing at every phase.",
            "implementation_order": [_make_eng_phase("Phase 0"), _make_eng_phase("Phase 1")],
            "risk_areas": [],
            "testing_strategy": "Full test coverage at each development stage.",
        }
        sub2 = {
            "_source_specialist": "b",
            "strategy": "Build on top of the existing infrastructure layer.",
            "implementation_order": [_make_eng_phase("Phase 0"), _make_eng_phase("Phase 2")],
            "risk_areas": [],
            "testing_strategy": "Integration testing for cross-service communication.",
        }
        result = merge_engineering_plan_artifacts([sub1, sub2])
        phase_names = [p["phase"] for p in result["implementation_order"] if isinstance(p, dict)]
        assert len(phase_names) == len(set(phase_names))

    def test_merge_metadata_present(self):
        sub = {
            "_source_specialist": "test_specialist",
            "strategy": "Build incrementally with tests at each step.",
            "implementation_order": [_make_eng_phase("Phase 0")],
            "risk_areas": [],
            "testing_strategy": "Full test coverage at each development stage.",
        }
        result = merge_engineering_plan_artifacts([sub])
        assert "test_specialist" in result["merge_metadata"]["source_specialists"]


# ===================================================================
# _topo_sort_phases
# ===================================================================


class TestTopoSortPhases:
    def test_no_deps(self):
        phases = [_make_eng_phase("A"), _make_eng_phase("B")]
        result = _topo_sort_phases(phases)
        assert len(result) == 2

    def test_linear_chain(self):
        phases = [
            _make_eng_phase("B", deps=["A"]),
            _make_eng_phase("A"),
        ]
        result = _topo_sort_phases(phases)
        names = [p["phase"] for p in result]
        assert names.index("A") < names.index("B")

    def test_string_phases_come_first(self):
        phases = ["raw_phase", _make_eng_phase("DictPhase")]
        result = _topo_sort_phases(phases)
        assert result[0] == "raw_phase"

    def test_cycle_does_not_crash(self):
        phases = [
            _make_eng_phase("A", deps=["B"]),
            _make_eng_phase("B", deps=["A"]),
        ]
        result = _topo_sort_phases(phases)
        assert len(result) == 2  # both should appear


# ===================================================================
# _merge_testing_strategies
# ===================================================================


class TestMergeTestingStrategies:
    def test_string_only(self):
        result = _merge_testing_strategies(["pytest", "jest"])
        assert "pytest" in result
        assert "jest" in result

    def test_dict_merge(self):
        result = _merge_testing_strategies([
            {"unit": "pytest", "integration": "httpx", "e2e": "", "manual": ""},
            {"unit": "jest", "integration": "", "e2e": "playwright", "manual": ""},
        ])
        assert isinstance(result, dict)
        assert "pytest" in result["unit"]
        assert "jest" in result["unit"]
        assert "playwright" in result["e2e"]

    def test_none_values_skipped(self):
        result = _merge_testing_strategies([None, "pytest"])
        assert "pytest" in result


# ===================================================================
# merge_ux_artifacts
# ===================================================================


class TestMergeUxArtifacts:
    def test_empty_raises(self):
        with pytest.raises(ValueError, match="empty"):
            merge_ux_artifacts([])

    def test_flows_deduplicated_by_name(self):
        sub1 = {
            "_source_specialist": "ux_a",
            "flows": [_make_flow("FLOW-001", "Login"), _make_flow("FLOW-002", "Signup")],
            "components": [],
            "responsive_behavior": {},
        }
        sub2 = {
            "_source_specialist": "ux_b",
            "flows": [_make_flow("FLOW-003", "Login"), _make_flow("FLOW-004", "Dashboard")],
            "components": [],
            "responsive_behavior": {},
        }
        result = merge_ux_artifacts([sub1, sub2])
        flow_names = [f["name"] for f in result["flows"]]
        assert flow_names == ["Login", "Signup", "Dashboard"]

    def test_components_deduplicated_by_name(self):
        sub1 = {
            "_source_specialist": "ux_a",
            "flows": [_make_flow()],
            "components": [_make_ux_component("Header"), _make_ux_component("Footer")],
            "responsive_behavior": {},
        }
        sub2 = {
            "_source_specialist": "ux_b",
            "flows": [_make_flow("FLOW-002", "Other")],
            "components": [_make_ux_component("Header"), _make_ux_component("Sidebar")],
            "responsive_behavior": {},
        }
        result = merge_ux_artifacts([sub1, sub2])
        comp_names = [c["name"] for c in result["components"]]
        assert comp_names == ["Header", "Footer", "Sidebar"]

    def test_responsive_behavior_merged(self):
        sub1 = {
            "_source_specialist": "ux_a",
            "flows": [_make_flow()],
            "components": [],
            "responsive_behavior": {"mobile": "stack", "tablet": "grid"},
        }
        sub2 = {
            "_source_specialist": "ux_b",
            "flows": [_make_flow("FLOW-002", "Other")],
            "components": [],
            "responsive_behavior": {"desktop": "sidebar"},
        }
        result = merge_ux_artifacts([sub1, sub2])
        assert result["responsive_behavior"] == {"mobile": "stack", "tablet": "grid", "desktop": "sidebar"}

    def test_merge_metadata_present(self):
        sub = {
            "_source_specialist": "ux_test",
            "flows": [_make_flow()],
            "components": [],
            "responsive_behavior": {},
        }
        result = merge_ux_artifacts([sub])
        assert "merge_metadata" in result
        assert "ux_test" in result["merge_metadata"]["source_specialists"]


# ===================================================================
# merge_task_breakdown_artifacts
# ===================================================================


class TestMergeTaskBreakdownArtifacts:
    def test_empty_raises(self):
        with pytest.raises(ValueError, match="empty"):
            merge_task_breakdown_artifacts([])

    def test_tasks_concatenated(self):
        sub1 = {
            "_source_specialist": "agent_a",
            "tasks": [_make_task("TASK-001"), _make_task("TASK-002")],
        }
        sub2 = {
            "_source_specialist": "agent_b",
            "tasks": [_make_task("TASK-003")],
        }
        result = merge_task_breakdown_artifacts([sub1, sub2])
        assert len(result["tasks"]) == 3

    def test_duplicate_task_id_raises(self):
        sub1 = {"_source_specialist": "a", "tasks": [_make_task("TASK-001")]}
        sub2 = {"_source_specialist": "b", "tasks": [_make_task("TASK-001")]}
        with pytest.raises(ValueError, match="Duplicate task_id"):
            merge_task_breakdown_artifacts([sub1, sub2])

    def test_invalid_dependency_raises(self):
        sub = {
            "_source_specialist": "a",
            "tasks": [_make_task("TASK-001", deps=["TASK-999"])],
        }
        with pytest.raises(ValueError, match="does not exist"):
            merge_task_breakdown_artifacts([sub])

    def test_valid_dependencies_pass(self):
        sub = {
            "_source_specialist": "a",
            "tasks": [
                _make_task("TASK-001"),
                _make_task("TASK-002", deps=["TASK-001"]),
            ],
        }
        result = merge_task_breakdown_artifacts([sub])
        assert len(result["tasks"]) == 2

    def test_merge_metadata_present(self):
        sub = {
            "_source_specialist": "task_agent",
            "tasks": [_make_task("TASK-001")],
        }
        result = merge_task_breakdown_artifacts([sub])
        assert "task_agent" in result["merge_metadata"]["source_specialists"]

    def test_cross_artifact_dependencies_valid(self):
        sub1 = {"_source_specialist": "a", "tasks": [_make_task("TASK-001")]}
        sub2 = {"_source_specialist": "b", "tasks": [_make_task("TASK-002", deps=["TASK-001"])]}
        result = merge_task_breakdown_artifacts([sub1, sub2])
        assert len(result["tasks"]) == 2


# ===================================================================
# MergeValidationError
# ===================================================================


class TestMergeValidationError:
    def test_attributes(self):
        err = MergeValidationError("architecture", ["err1", "err2"])
        assert err.artifact_name == "architecture"
        assert err.errors == ["err1", "err2"]
        assert "architecture" in str(err)

    def test_inheritance(self):
        assert issubclass(MergeValidationError, Exception)


# ===================================================================
# Integration: validate result matches Pydantic models
# ===================================================================


class TestMergeProducesValidArtifacts:
    """End-to-end: merged output must pass Pydantic validation."""

    def test_architecture_validates(self):
        subs = [
            _make_arch_sub("nextjs_architect"),
            _make_arch_sub("database_architect_specialist"),
        ]
        result = merge_architecture_artifacts(subs)
        # If we get here without MergeValidationError, validation passed
        assert result["components"]
        assert result["tech_decisions"]

    def test_engineering_plan_validates(self):
        sub = {
            "_source_specialist": "planner",
            "strategy": "Build incrementally with tests at each step and phase.",
            "implementation_order": [_make_eng_phase("Phase 0", tasks=["TASK-001"])],
            "risk_areas": [{"area": "Perf", "risk": "Slow", "mitigation": "Cache"}],
            "testing_strategy": {"unit": "pytest", "integration": "httpx", "e2e": "", "manual": ""},
        }
        result = merge_engineering_plan_artifacts([sub])
        assert result["strategy"]

    def test_ux_validates(self):
        sub = {
            "_source_specialist": "ux_agent",
            "flows": [_make_flow()],
            "components": [_make_ux_component()],
            "responsive_behavior": {"mobile": "stack"},
        }
        result = merge_ux_artifacts([sub])
        assert result["flows"]

    def test_task_breakdown_validates(self):
        sub = {
            "_source_specialist": "task_agent",
            "tasks": [_make_task("TASK-001"), _make_task("TASK-002", deps=["TASK-001"])],
        }
        result = merge_task_breakdown_artifacts([sub])
        assert len(result["tasks"]) == 2
