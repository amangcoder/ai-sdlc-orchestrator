"""Per-artifact-type merge functions for fan-out phase reconciliation.

Each merge function accepts a list of sub-artifacts (one per specialist agent)
plus optional namespace memory entries, deduplicates and resolves conflicts
deterministically, injects ``merge_metadata``, and validates the result against
the artifact's Pydantic model before returning.

Domain-authority rules for tech-decision conflicts
---------------------------------------------------
* Database-layer concerns → Database Architect wins
* Frontend / UI / styling concerns → Next.js Architect wins
* Backend DI / modules / services → NestJS Architect wins
* Mobile / cross-platform concerns → Flutter Architect wins
* AI / LLM / agent / tool-use concerns → LLM/Agentic Architect wins

Worktree note: these merge functions intentionally run from the orchestrator
cwd (no worktree) so they share ``./.claude-flow/memory.db``.  Worktree-
isolated engineer memory sharing is tracked as a separate follow-up.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from orchestrator.models import (
    ARTIFACT_MODELS,
    Architecture,
    EngineeringPlan,
    TaskList,
    UXSpec,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Domain-authority mapping: keyword patterns → authoritative specialist
# ---------------------------------------------------------------------------

# Maps specialist domain tags to the specialist name used as the authority.
# When two specialists emit conflicting tech decisions for the same concern
# key, the specialist whose domain matches the concern wins.
DOMAIN_AUTHORITY: list[tuple[list[str], str]] = [
    (
        ["database", "db", "schema", "index", "migration", "sql", "data-layer",
         "data_layer", "orm", "query", "table", "column", "relation",
         "postgres", "mysql", "sqlite", "mongo", "redis", "cache",
         "data access", "repository"],
        "database_architect_specialist",
    ),
    (
        ["frontend", "ui", "ux", "css", "styling", "react", "next.js", "nextjs",
         "component", "page", "layout", "theme", "responsive", "client-side",
         "browser", "dom", "ssr", "ssg", "hydration", "tailwind"],
        "nextjs_architect",
    ),
    (
        ["backend", "api", "rest", "graphql", "di", "dependency injection",
         "module", "service", "controller", "guard", "interceptor", "pipe",
         "middleware", "nestjs", "nest.js", "server-side", "endpoint",
         "authentication", "authorization"],
        "nestjs_architect",
    ),
    (
        ["mobile", "flutter", "dart", "ios", "android", "cross-platform",
         "widget", "native", "app store", "play store"],
        "flutter_architect",
    ),
    (
        ["llm", "ai", "agent", "tool-use", "tool_use", "prompt", "embedding",
         "vector", "rag", "chain", "langchain", "openai", "anthropic",
         "claude", "gpt", "agentic", "mcp"],
        "llm_agentic_architect",
    ),
]


def _now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _build_merge_metadata(
    source_specialists: list[str],
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a ``merge_metadata`` dict with standard fields.

    Args:
        source_specialists: List of specialist identifiers that contributed
            sub-artifacts to this merge.
        extra: Optional additional key/value pairs to include.

    Returns:
        A dict suitable for embedding as ``merge_metadata`` in the final
        artifact.
    """
    meta: dict[str, Any] = {
        "source_specialists": sorted(set(source_specialists)),
        "merge_timestamp": _now_iso(),
    }
    if extra:
        meta.update(extra)
    return meta


# ---------------------------------------------------------------------------
# Validation helper
# ---------------------------------------------------------------------------


class MergeValidationError(Exception):
    """Raised when a merged artifact fails schema / Pydantic validation."""

    def __init__(self, artifact_name: str, errors: list[str]) -> None:
        self.artifact_name = artifact_name
        self.errors = errors
        super().__init__(
            f"Merged {artifact_name} artifact failed validation: "
            + "; ".join(errors)
        )


def validate_merged_artifact(artifact: dict[str, Any], artifact_name: str) -> None:
    """Validate *artifact* against its Pydantic model.

    Raises :class:`MergeValidationError` if validation fails.  Validation is
    intentionally Pydantic-only (not JSON-schema-file) because the merge step
    operates on in-memory dicts, not on-disk files.

    Args:
        artifact: The merged artifact dict.
        artifact_name: Key into ``ARTIFACT_MODELS`` (e.g. ``"architecture"``).

    Raises:
        MergeValidationError: If validation finds errors.
    """
    model_cls = ARTIFACT_MODELS.get(artifact_name)
    if model_cls is None:
        logger.warning(
            "No Pydantic model registered for artifact '%s'; skipping validation",
            artifact_name,
        )
        return

    # Strip merge_metadata before validation so it doesn't trigger
    # "extra fields" errors from strict Pydantic models.
    data_for_validation = {
        k: v for k, v in artifact.items() if k != "merge_metadata"
    }

    try:
        model_cls.model_validate(data_for_validation)
    except ValidationError as exc:
        errors = [
            f"{'.'.join(str(loc) for loc in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        ]
        raise MergeValidationError(artifact_name, errors) from exc


# ---------------------------------------------------------------------------
# Tech-decision conflict resolution
# ---------------------------------------------------------------------------


def _classify_domain(concern_text: str) -> str | None:
    """Return the authoritative specialist for a concern string, or ``None``.

    Matching is case-insensitive substring search across all keywords for
    each domain.  The *first* matching domain wins (domains are ordered from
    most-specific to least-specific in ``DOMAIN_AUTHORITY``).
    """
    lower = concern_text.lower()
    for keywords, specialist in DOMAIN_AUTHORITY:
        for kw in keywords:
            if len(kw) <= 3:
                # Short tokens use word-boundary regex to avoid false positives:
                # e.g. 'di' in 'embeddings', 'dom' in 'domain', 'ux' in 'flux'.
                if re.search(r"\b" + re.escape(kw) + r"\b", lower):
                    return specialist
            else:
                if kw in lower:
                    return specialist
    return None


def resolve_tech_decision_conflicts(
    decisions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Deduplicate and resolve conflicting tech decisions.

    Decisions are grouped by their ``decision`` key (the concern).  When
    multiple specialists emit a decision with the same concern text:

    1. If one specialist is the domain authority for that concern, its
       version wins.
    2. If no domain authority matches, the *first* decision encountered is
       kept (stable, deterministic order).

    Each surviving decision is annotated with ``_resolved_by`` (for
    debugging) when a conflict was resolved.

    Args:
        decisions: Flat list of tech-decision dicts, each expected to have
            at least ``decision`` and ``rationale`` keys, and optionally a
            ``_source_specialist`` tag injected by the fan-out coordinator.

    Returns:
        Deduplicated list of tech decisions, with conflicts resolved by
        domain authority.
    """
    if not decisions:
        return []

    # Group by normalised decision text (the "concern key").
    groups: dict[str, list[dict[str, Any]]] = {}
    for dec in decisions:
        key = dec.get("decision", "").strip().lower()
        groups.setdefault(key, []).append(dec)

    resolved: list[dict[str, Any]] = []
    for _key, group in groups.items():
        if len(group) == 1:
            winner = _strip_internal_keys(group[0])
            resolved.append(winner)
            continue

        # Multiple specialists — check domain authority
        authority = _classify_domain(_key)
        winner = None
        if authority:
            for dec in group:
                if dec.get("_source_specialist") == authority:
                    winner = dict(dec)
                    winner["_resolved_by"] = f"domain_authority:{authority}"
                    break

        if winner is None:
            # No authority match → keep first (deterministic)
            winner = dict(group[0])
            winner["_resolved_by"] = "first_encountered"

        resolved.append(_strip_internal_keys(winner))

    return resolved


def _strip_internal_keys(d: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *d* without internal ``_``-prefixed keys."""
    return {k: v for k, v in d.items() if not k.startswith("_")}


# ---------------------------------------------------------------------------
# Architecture merge
# ---------------------------------------------------------------------------


def merge_architecture_artifacts(
    sub_artifacts: list[dict[str, Any]],
    namespace_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge per-specialist architecture sub-artifacts into a unified artifact.

    * ``components`` are deduplicated by ``name`` (first occurrence wins).
    * ``tech_decisions`` are conflict-resolved via domain authority.
    * ``data_flow`` entries are concatenated (duplicates possible; downstream
      consumers are expected to handle that).
    * ``constraints`` are deduplicated by exact string equality.
    * ``directory_structure`` entries are deduplicated.
    * ``merge_metadata`` is injected.

    Args:
        sub_artifacts: List of partial architecture dicts from each specialist.
        namespace_entries: Optional list of memory namespace entries for
            additional context (currently unused but reserved for future use).

    Returns:
        A validated, unified architecture artifact dict.

    Raises:
        MergeValidationError: If the merged result fails schema validation.
        ValueError: If *sub_artifacts* is empty.
    """
    if not sub_artifacts:
        raise ValueError("Cannot merge an empty list of architecture sub-artifacts")

    specialists: list[str] = []

    # --- Components: deduplicate by name ---
    seen_components: dict[str, dict[str, Any]] = {}
    for artifact in sub_artifacts:
        specialist = artifact.get("_source_specialist", "unknown")
        specialists.append(specialist)
        for comp in artifact.get("components", []):
            name = comp.get("name", "")
            if name not in seen_components:
                seen_components[name] = comp

    # --- Tech decisions: conflict-resolve ---
    all_decisions: list[dict[str, Any]] = []
    for artifact in sub_artifacts:
        specialist = artifact.get("_source_specialist", "unknown")
        for dec in artifact.get("tech_decisions", []):
            tagged = dict(dec)
            tagged["_source_specialist"] = specialist
            all_decisions.append(tagged)
    merged_decisions = resolve_tech_decision_conflicts(all_decisions)

    # --- Data flow: concatenate ---
    all_data_flow: list[Any] = []
    for artifact in sub_artifacts:
        df = artifact.get("data_flow", [])
        if isinstance(df, list):
            all_data_flow.extend(df)
        elif isinstance(df, str) and df.strip():
            # Some sub-artifacts might return data_flow as a string
            all_data_flow.append({"from": "see_description", "to": "see_description",
                                  "data": df, "trigger": "merged_string_entry"})

    # --- Constraints: deduplicate ---
    all_constraints: list[str] = []
    seen_constraints: set[str] = set()
    for artifact in sub_artifacts:
        for c in artifact.get("constraints", []):
            if c not in seen_constraints:
                seen_constraints.add(c)
                all_constraints.append(c)

    # --- Directory structure: deduplicate ---
    all_dirs: list[str] = []
    seen_dirs: set[str] = set()
    for artifact in sub_artifacts:
        ds = artifact.get("directory_structure", [])
        if isinstance(ds, list):
            for d in ds:
                if isinstance(d, str) and d not in seen_dirs:
                    seen_dirs.add(d)
                    all_dirs.append(d)

    # Guard against empty tech_decisions: Architecture has Field(min_length=1).
    # When specialists return no decisions, inject a placeholder so the phase
    # can complete; operators should investigate why sub-agents produced nothing.
    if not merged_decisions:
        logger.warning(
            "merge_architecture_artifacts: no tech_decisions from %d sub-artifacts;"
            " injecting placeholder TechDecision to satisfy min_length=1 constraint",
            len(sub_artifacts),
        )
        merged_decisions = [
            {
                "decision": "placeholder_tech_decision",
                "rationale": (
                    "Placeholder — no tech decisions were produced by architecture "
                    "specialist sub-agents. Check sub-agent output for field name "
                    "variants or empty responses."
                ),
            }
        ]

    # Guard against empty data_flow: Architecture also requires ≥1 entry.
    if not all_data_flow:
        logger.warning(
            "merge_architecture_artifacts: no data_flow entries from %d sub-artifacts;"
            " injecting placeholder entry to satisfy min_length=1 constraint",
            len(sub_artifacts),
        )
        all_data_flow = [
            {
                "from": "placeholder_source",
                "to": "placeholder_destination",
                "data": "placeholder — no data flow entries produced by sub-agents",
                "trigger": "merged_placeholder",
            }
        ]

    merged: dict[str, Any] = {
        "components": list(seen_components.values()),
        "data_flow": all_data_flow,
        "tech_decisions": merged_decisions,
        "constraints": all_constraints,
        "directory_structure": all_dirs if all_dirs else None,
        "merge_metadata": _build_merge_metadata(specialists),
    }

    validate_merged_artifact(merged, "architecture")
    return merged


# ---------------------------------------------------------------------------
# Engineering plan merge
# ---------------------------------------------------------------------------


def merge_engineering_plan_artifacts(
    sub_artifacts: list[dict[str, Any]],
    namespace_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge per-requirement engineering sub-plans into a unified plan.

    * ``strategy`` strings are concatenated (newline-separated).
    * ``implementation_order`` phases are collected and topologically ordered
      by their ``dependencies`` field.
    * ``risk_areas`` are deduplicated by ``(area, risk)`` tuple.
    * ``testing_strategy`` sections are merged.
    * ``merge_metadata`` is injected.

    Args:
        sub_artifacts: List of partial engineering-plan dicts.
        namespace_entries: Optional namespace memory entries.

    Returns:
        A validated, unified engineering_plan artifact dict.

    Raises:
        MergeValidationError: If the merged result fails schema validation.
        ValueError: If *sub_artifacts* is empty.
    """
    if not sub_artifacts:
        raise ValueError("Cannot merge an empty list of engineering plan sub-artifacts")

    specialists: list[str] = []

    # --- Strategy: concatenate ---
    strategies: list[str] = []
    for artifact in sub_artifacts:
        specialists.append(artifact.get("_source_specialist", "unknown"))
        s = artifact.get("strategy", "")
        if isinstance(s, str) and s.strip():
            strategies.append(s.strip())
    merged_strategy = "\n\n".join(strategies) if strategies else "Merged engineering plan."

    # --- Implementation order: collect phases and sort by dependencies ---
    all_phases: list[dict[str, Any] | str] = []
    seen_phase_names: set[str] = set()
    for artifact in sub_artifacts:
        for phase in artifact.get("implementation_order", []):
            if isinstance(phase, str):
                if phase not in seen_phase_names:
                    seen_phase_names.add(phase)
                    all_phases.append(phase)
            elif isinstance(phase, dict):
                phase_name = phase.get("phase", "")
                if phase_name not in seen_phase_names:
                    seen_phase_names.add(phase_name)
                    all_phases.append(phase)

    # Topological sort of dict phases by their dependencies
    all_phases = _topo_sort_phases(all_phases)

    # --- Risk areas: deduplicate by (area, risk) ---
    all_risks: list[dict[str, Any] | str] = []
    seen_risks: set[tuple[str, str]] = set()
    for artifact in sub_artifacts:
        for risk in artifact.get("risk_areas", []):
            if isinstance(risk, str):
                key = (risk, "")
                if key not in seen_risks:
                    seen_risks.add(key)
                    all_risks.append(risk)
            elif isinstance(risk, dict):
                key = (risk.get("area", ""), risk.get("risk", ""))
                if key not in seen_risks:
                    seen_risks.add(key)
                    all_risks.append(risk)

    # --- Testing strategy: merge ---
    merged_testing = _merge_testing_strategies(
        [a.get("testing_strategy") for a in sub_artifacts]
    )

    merged: dict[str, Any] = {
        "strategy": merged_strategy,
        "implementation_order": all_phases if all_phases else [
            {"phase": "Phase 0", "description": "Default phase", "tasks": [], "dependencies": []}
        ],
        "risk_areas": all_risks,
        "testing_strategy": merged_testing,
        "merge_metadata": _build_merge_metadata(specialists),
    }

    validate_merged_artifact(merged, "engineering_plan")
    return merged


def _topo_sort_phases(phases: list[dict[str, Any] | str]) -> list[dict[str, Any] | str]:
    """Sort implementation phases topologically by ``dependencies``.

    String phases (no dependencies) come first, then dict phases in
    dependency order.  Falls back to insertion order on cycles.
    """
    str_phases = [p for p in phases if isinstance(p, str)]
    dict_phases = [p for p in phases if isinstance(p, dict)]

    if not dict_phases:
        return phases

    # Build adjacency
    name_to_phase: dict[str, dict[str, Any]] = {}
    for p in dict_phases:
        name_to_phase[p.get("phase", "")] = p

    # Kahn's algorithm — pre-compute a dependents adjacency map (O(n+e))
    # so the inner loop is O(dependents) rather than O(n) per dequeued phase.
    in_degree: dict[str, int] = {p.get("phase", ""): 0 for p in dict_phases}
    dependents_adj: dict[str, list[str]] = {p.get("phase", ""): [] for p in dict_phases}
    for p in dict_phases:
        pname = p.get("phase", "")
        for dep in p.get("dependencies", []):
            if dep in in_degree:
                in_degree[pname] = in_degree.get(pname, 0) + 1
                if dep in dependents_adj:
                    dependents_adj[dep].append(pname)

    queue = [name for name, deg in in_degree.items() if deg == 0]
    sorted_names: list[str] = []

    while queue:
        queue.sort()  # deterministic
        node = queue.pop(0)
        sorted_names.append(node)
        for pname in dependents_adj.get(node, []):
            in_degree[pname] -= 1
            if in_degree[pname] == 0:
                queue.append(pname)

    # Append any remaining (cycle or unlinked)
    for p in dict_phases:
        pname = p.get("phase", "")
        if pname not in sorted_names:
            sorted_names.append(pname)

    sorted_dict_phases = [name_to_phase[n] for n in sorted_names if n in name_to_phase]
    return str_phases + sorted_dict_phases


def _merge_testing_strategies(strategies: list[Any]) -> str | dict[str, str]:
    """Merge multiple testing_strategy values into one.

    Handles both string and dict forms.  Dict entries are merged per
    section (unit, integration, e2e, manual).
    """
    sections: dict[str, list[str]] = {
        "unit": [], "integration": [], "e2e": [], "manual": [],
    }
    string_parts: list[str] = []

    for s in strategies:
        if s is None:
            continue
        if isinstance(s, str):
            string_parts.append(s)
        elif isinstance(s, dict):
            for key in sections:
                val = s.get(key, "")
                if val and val not in sections[key]:
                    sections[key].append(val)

    # If only string strategies were provided, return concatenated string
    if string_parts and not any(sections.values()):
        return "; ".join(string_parts)

    # Otherwise build a dict
    merged: dict[str, str] = {}
    for key, vals in sections.items():
        if vals:
            merged[key] = "; ".join(vals)
        elif string_parts:
            merged[key] = "; ".join(string_parts)
        else:
            merged[key] = ""

    return merged if merged else "No testing strategy provided."


# ---------------------------------------------------------------------------
# UX merge
# ---------------------------------------------------------------------------


def merge_ux_artifacts(
    sub_artifacts: list[dict[str, Any]],
    namespace_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge per-requirement UX sub-artifacts into a unified UX spec.

    * ``flows`` are deduplicated by ``name`` (first occurrence wins).
    * ``components`` are deduplicated by ``name``.
    * ``responsive_behavior`` dicts are merged (later values override
      earlier ones for the same key).
    * ``merge_metadata`` is injected.

    Args:
        sub_artifacts: List of partial UX spec dicts.
        namespace_entries: Optional namespace memory entries.

    Returns:
        A validated, unified ux_spec artifact dict.

    Raises:
        MergeValidationError: If the merged result fails schema validation.
        ValueError: If *sub_artifacts* is empty.
    """
    if not sub_artifacts:
        raise ValueError("Cannot merge an empty list of UX sub-artifacts")

    specialists: list[str] = []

    # --- Flows: deduplicate by name ---
    seen_flow_names: set[str] = set()
    merged_flows: list[dict[str, Any]] = []
    for artifact in sub_artifacts:
        specialists.append(artifact.get("_source_specialist", "unknown"))
        for flow in artifact.get("flows", []):
            name = flow.get("name", "")
            if name not in seen_flow_names:
                seen_flow_names.add(name)
                merged_flows.append(flow)

    # --- Components: deduplicate by name ---
    seen_comp_names: set[str] = set()
    merged_components: list[dict[str, Any]] = []
    for artifact in sub_artifacts:
        for comp in artifact.get("components", []):
            name = comp.get("name", "")
            if name not in seen_comp_names:
                seen_comp_names.add(name)
                merged_components.append(comp)

    # --- Responsive behavior: merge dicts ---
    merged_responsive: dict[str, str] = {}
    for artifact in sub_artifacts:
        rb = artifact.get("responsive_behavior", {})
        if isinstance(rb, dict):
            merged_responsive.update(rb)

    # Guard against empty flows: UXSpec has flows: list[UXFlow] = Field(min_length=1).
    # When sub-artifacts fail or use a different field name (e.g. 'user_flows'),
    # merged_flows will be empty and validation will raise MergeValidationError.
    # Inject a minimal placeholder so the UX phase can complete; operators
    # should investigate why sub-agents produced no flows.
    if not merged_flows:
        logger.warning(
            "merge_ux_artifacts: no flows collected from %d sub-artifacts "
            "(agents may have used a different field name such as 'user_flows'); "
            "injecting placeholder flow to satisfy UXSpec min_length=1",
            len(sub_artifacts),
        )
        merged_flows = [
            {
                "name": "placeholder_flow",
                "description": (
                    "Placeholder flow — no flows were produced by UX sub-agents. "
                    "Check agent output for 'user_flows' or other field variants."
                ),
                "steps": [],
            }
        ]

    merged: dict[str, Any] = {
        "flows": merged_flows,
        "components": merged_components,
        "responsive_behavior": merged_responsive,
        "merge_metadata": _build_merge_metadata(specialists),
    }

    validate_merged_artifact(merged, "ux_spec")
    return merged


# ---------------------------------------------------------------------------
# Task breakdown merge
# ---------------------------------------------------------------------------


def merge_task_breakdown_artifacts(
    sub_artifacts: list[dict[str, Any]],
    namespace_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Merge per-task breakdown sub-artifacts into a unified task list.

    * Task lists are concatenated from all sub-artifacts.
    * ``task_id`` uniqueness is verified; duplicates raise ``ValueError``.
    * All ``dependencies`` references are validated against the full set of
      task IDs.
    * ``merge_metadata`` is injected.

    Args:
        sub_artifacts: List of partial task-list dicts (each with a ``tasks``
            key).
        namespace_entries: Optional namespace memory entries.

    Returns:
        A validated, unified tasks artifact dict.

    Raises:
        MergeValidationError: If the merged result fails schema validation.
        ValueError: If *sub_artifacts* is empty, task IDs are duplicated, or
            dependencies reference non-existent task IDs.
    """
    if not sub_artifacts:
        raise ValueError("Cannot merge an empty list of task breakdown sub-artifacts")

    specialists: list[str] = []
    all_tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for artifact in sub_artifacts:
        specialists.append(artifact.get("_source_specialist", "unknown"))
        for task in artifact.get("tasks", []):
            tid = task.get("task_id", "")
            if tid in seen_ids:
                raise ValueError(
                    f"Duplicate task_id '{tid}' found during task breakdown merge"
                )
            seen_ids.add(tid)
            all_tasks.append(task)

    # Validate dependency references — check both field name variants.
    # The canonical field is ``dependencies`` (per the Task Pydantic model),
    # but agents may also emit ``depends_on`` (the PM task-list key).  Validate
    # both so cross-reference errors are surfaced regardless of field name used.
    invalid_deps: list[str] = []
    for task in all_tasks:
        tid = task.get("task_id", "")
        dep_refs = list(task.get("dependencies", []))
        dep_refs_alt = task.get("depends_on")
        if isinstance(dep_refs_alt, list):
            dep_refs.extend(dep_refs_alt)
        elif isinstance(dep_refs_alt, str) and dep_refs_alt:
            dep_refs.append(dep_refs_alt)
        for dep in dep_refs:
            if dep not in seen_ids:
                invalid_deps.append(
                    f"Task '{tid}' depends on '{dep}' which does not exist"
                )

    if invalid_deps:
        raise ValueError(
            "Invalid dependency references in merged task breakdown: "
            + "; ".join(invalid_deps)
        )

    merged: dict[str, Any] = {
        "tasks": all_tasks,
        "merge_metadata": _build_merge_metadata(specialists),
    }

    validate_merged_artifact(merged, "tasks")
    return merged
