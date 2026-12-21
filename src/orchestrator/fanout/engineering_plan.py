"""EngineeringPlanFanOut: engineering-plan-phase coordinator for parallel agent fan-out.

Spawns one agent per requirement (standard mode) or per acceptance criterion
(thorough/paranoid mode) from the PRD.  Each agent emits a schema-validated
engineering sub-plan; a merge step consolidates all sub-plans into the single
``engineering_plan.json`` artifact that downstream phases expect.

Speed-mode branching
--------------------
* **turbo** — returns ``None`` immediately (single-agent fallback).
* **standard** — spawns one agent per requirement.
* **thorough / paranoid** — spawns one agent per acceptance criterion (finer
  granularity, grouped under their parent requirement).

Note: Fan-out phases intentionally run from the orchestrator cwd (no worktree)
so they share ``./.claude-flow/memory.db``.  Worktree-isolated engineer memory
sharing is out of scope — track as a follow-up.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
    FanOutDispatchResult,
)
from orchestrator.fanout.merge import merge_engineering_plan_artifacts
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult

if TYPE_CHECKING:
    from orchestrator.models import OrchestratorConfig
    from orchestrator.observability import RunLogger

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

_PHASE_NAME = "engineering_plan"
_NAMESPACE_PREFIX = "eng-plan"


# ── Public API ───────────────────────────────────────────────────────────────


async def run_engineering_plan_fanout(
    config: OrchestratorConfig,
    workspace: Path,
    feature_request: str,
    prd: dict[str, Any],
    speed_mode: SpeedMode,
    *,
    run_logger: RunLogger | None = None,
) -> FanOutDispatchResult | None:
    """Run the engineering-plan fan-out phase.

    Parameters
    ----------
    config:
        Orchestrator configuration.
    workspace:
        Path to the workspace directory containing artifacts.
    feature_request:
        The original feature request text.
    prd:
        The parsed PRD artifact dict (must contain ``requirements`` list and
        optionally ``acceptance_criteria``).
    speed_mode:
        Active speed mode — controls granularity of fan-out.
    run_logger:
        Optional run logger for structured event recording.

    Returns
    -------
    FanOutDispatchResult | None
        The merged engineering plan artifact, telemetry, and per-agent results.
        Returns ``None`` when ``speed_mode == TURBO`` (caller falls back to
        single-agent path).
    """
    # ── Turbo gate ────────────────────────────────────────────────────────
    if speed_mode == SpeedMode.TURBO:
        logger.info(
            "speed_mode=turbo — skipping engineering-plan fan-out"
        )
        return None

    coordinator = FanOutCoordinator(
        phase_name=_PHASE_NAME,
        config=config,
        workspace=workspace,
        run_logger=run_logger,
    )

    # ── Seed memory with upstream context ─────────────────────────────────
    await coordinator.seed_memory(
        {
            "feature_request": feature_request,
            "prd": prd,
        }
    )

    # ── Build agent specs based on speed mode ─────────────────────────────
    if speed_mode in (SpeedMode.THOROUGH, SpeedMode.PARANOID):
        agents = _build_per_ac_agents(prd, feature_request)
        logger.info(
            "Engineering-plan fan-out: per-AC mode (%d agents) for speed_mode=%s",
            len(agents),
            speed_mode.value,
        )
    else:
        # STANDARD (and AUTO, which defaults to standard-level fan-out)
        agents = _build_per_requirement_agents(prd, feature_request)
        logger.info(
            "Engineering-plan fan-out: per-requirement mode (%d agents) for speed_mode=%s",
            len(agents),
            speed_mode.value,
        )

    if not agents:
        logger.warning(
            "No agents to dispatch for engineering-plan fan-out — "
            "PRD may have no requirements/acceptance_criteria"
        )
        return None

    # ── Merge function ────────────────────────────────────────────────────
    async def _merge_fn(results: list[GraphExecutionResult]) -> dict[str, Any]:
        return _merge_engineering_results(results)

    # ── Dispatch (all agents in a single wave — no inter-dependencies) ────
    return await coordinator.dispatch(agents=agents, merge_fn=_merge_fn)


# ── Agent-spec builders ──────────────────────────────────────────────────────


def _build_per_requirement_agents(
    prd: dict[str, Any],
    feature_request: str,
) -> list[FanOutAgentSpec]:
    """Build one :class:`FanOutAgentSpec` per requirement in the PRD.

    Returns an empty list when the PRD contains no requirements.
    """
    requirements = prd.get("requirements", [])
    agents: list[FanOutAgentSpec] = []

    for req in requirements:
        req_id = req.get("id", "unknown")
        description = req.get("description", "")
        priority = req.get("priority", "must")

        agent_id = f"eng-plan-{req_id}"
        namespace_key = f"{_NAMESPACE_PREFIX}/req-{req_id}"

        prompt = _build_requirement_prompt(
            req_id=req_id,
            description=description,
            priority=priority,
            feature_request=feature_request,
        )

        agents.append(
            FanOutAgentSpec(
                agent_id=agent_id,
                namespace_key=namespace_key,
                role=AgentRole.PER_REQUIREMENT_ENG_PLANNER.value,
                prompt=prompt,
                depends_on=[],  # no inter-agent dependencies
                model=ModelTier.SONNET,
            )
        )

    return agents


def _build_per_ac_agents(
    prd: dict[str, Any],
    feature_request: str,
) -> list[FanOutAgentSpec]:
    """Build one :class:`FanOutAgentSpec` per acceptance criterion in the PRD.

    Acceptance criteria may live under each requirement's ``acceptance_criteria``
    list *or* at the top-level ``acceptance_criteria`` list in the PRD.  Both
    shapes are supported.

    Returns an empty list when no acceptance criteria are found.
    """
    agents: list[FanOutAgentSpec] = []

    # ── Strategy 1: per-requirement acceptance_criteria ────────────────────
    requirements = prd.get("requirements", [])
    for req in requirements:
        req_id = req.get("id", "unknown")
        req_desc = req.get("description", "")
        priority = req.get("priority", "must")
        acs = req.get("acceptance_criteria", [])

        # Track seen AC IDs within this requirement to disambiguate duplicates
        # (e.g. multiple plain-string ACs that all parse to ac_id="unknown").
        seen_ac_ids_in_req: dict[str, int] = {}

        for ac in acs:
            ac_id, ac_text = _parse_ac(ac)

            # Disambiguate collisions — append a counter suffix when ac_id
            # was already seen under this requirement.
            collision_count = seen_ac_ids_in_req.get(ac_id, 0)
            seen_ac_ids_in_req[ac_id] = collision_count + 1
            unique_ac_id = ac_id if collision_count == 0 else f"{ac_id}-{collision_count}"

            agent_id = f"eng-plan-{req_id}-ac-{unique_ac_id}"
            namespace_key = f"{_NAMESPACE_PREFIX}/req-{req_id}-ac-{unique_ac_id}"

            prompt = _build_ac_prompt(
                req_id=req_id,
                req_description=req_desc,
                priority=priority,
                ac_id=unique_ac_id,
                ac_text=ac_text,
                feature_request=feature_request,
            )

            agents.append(
                FanOutAgentSpec(
                    agent_id=agent_id,
                    namespace_key=namespace_key,
                    role=AgentRole.PER_REQUIREMENT_ENG_PLANNER.value,
                    prompt=prompt,
                    depends_on=[],
                    model=ModelTier.SONNET,
                )
            )

    # ── Strategy 2: top-level acceptance_criteria (fallback) ──────────────
    # If no per-requirement ACs were found, fall back to the top-level list.
    if not agents:
        top_level_acs = prd.get("acceptance_criteria", [])

        # Track seen AC IDs to disambiguate duplicates across top-level ACs.
        seen_top_level_ids: dict[str, int] = {}

        for ac in top_level_acs:
            ac_id, ac_text = _parse_ac(ac)

            # Disambiguate collisions — plain-string ACs all parse to "unknown".
            collision_count = seen_top_level_ids.get(ac_id, 0)
            seen_top_level_ids[ac_id] = collision_count + 1
            unique_ac_id = ac_id if collision_count == 0 else f"{ac_id}-{collision_count}"

            # Derive a synthetic req_id from the AC id when possible
            req_id = _derive_req_id_from_ac(unique_ac_id)
            agent_id = f"eng-plan-ac-{unique_ac_id}"
            namespace_key = f"{_NAMESPACE_PREFIX}/req-{req_id}-ac-{unique_ac_id}"

            prompt = _build_ac_prompt(
                req_id=req_id,
                req_description="(top-level acceptance criterion)",
                priority="must",
                ac_id=unique_ac_id,
                ac_text=ac_text,
                feature_request=feature_request,
            )

            agents.append(
                FanOutAgentSpec(
                    agent_id=agent_id,
                    namespace_key=namespace_key,
                    role=AgentRole.PER_REQUIREMENT_ENG_PLANNER.value,
                    prompt=prompt,
                    depends_on=[],
                    model=ModelTier.SONNET,
                )
            )

    return agents


# ── Prompt builders ──────────────────────────────────────────────────────────


def _build_requirement_prompt(
    *,
    req_id: str,
    description: str,
    priority: str,
    feature_request: str,
) -> str:
    """Build a prompt for a per-requirement engineering planner agent."""
    return (
        f"You are an engineering planner responsible for requirement {req_id}.\n\n"
        f"## Feature Request\n\n{feature_request}\n\n"
        f"## Your Requirement\n\n"
        f"**ID:** {req_id}\n"
        f"**Priority:** {priority}\n"
        f"**Description:** {description}\n\n"
        f"## Instructions\n\n"
        f"Produce a detailed engineering sub-plan for this requirement. Include:\n"
        f"- **strategy**: A concise summary of the implementation approach.\n"
        f"- **implementation_order**: A list of implementation phases with "
        f"descriptions, tasks, and dependency information.\n"
        f"- **risk_areas**: Potential risks, each with an 'area' and 'risk' key.\n"
        f"- **testing_strategy**: Unit, integration, e2e, and manual testing guidance.\n\n"
        f"Emit a JSON object with these four top-level keys.\n"
        f"Write your findings to memory under your assigned namespace key.\n"
    )


def _build_ac_prompt(
    *,
    req_id: str,
    req_description: str,
    priority: str,
    ac_id: str,
    ac_text: str,
    feature_request: str,
) -> str:
    """Build a prompt for a per-acceptance-criterion engineering planner agent."""
    return (
        f"You are an engineering planner responsible for acceptance criterion "
        f"{ac_id} under requirement {req_id}.\n\n"
        f"## Feature Request\n\n{feature_request}\n\n"
        f"## Parent Requirement\n\n"
        f"**ID:** {req_id}\n"
        f"**Priority:** {priority}\n"
        f"**Description:** {req_description}\n\n"
        f"## Your Acceptance Criterion\n\n"
        f"**AC ID:** {ac_id}\n"
        f"**Criterion:** {ac_text}\n\n"
        f"## Instructions\n\n"
        f"Produce a focused engineering sub-plan for this specific acceptance "
        f"criterion. Include:\n"
        f"- **strategy**: A concise summary of the implementation approach.\n"
        f"- **implementation_order**: Implementation phases with descriptions, "
        f"tasks, and dependency information.\n"
        f"- **risk_areas**: Potential risks, each with an 'area' and 'risk' key.\n"
        f"- **testing_strategy**: Testing guidance covering this criterion.\n\n"
        f"Emit a JSON object with these four top-level keys.\n"
        f"Write your findings to memory under your assigned namespace key.\n"
    )


# ── Helpers ──────────────────────────────────────────────────────────────────


def _parse_ac(ac: dict[str, Any] | str) -> tuple[str, str]:
    """Extract ``(ac_id, ac_text)`` from an acceptance criterion entry.

    Supports both dict (``{"id": "AC-001", "criteria": "..."}`` or
    ``{"id": "AC-001", "text": "..."}``) and plain-string forms.
    """
    if isinstance(ac, dict):
        ac_id = ac.get("id", ac.get("ac_id", "unknown"))
        ac_text = ac.get("criteria", ac.get("text", ac.get("description", "")))
        return str(ac_id), str(ac_text)
    # Plain string — generate a sequential id
    return "unknown", str(ac)


def _derive_req_id_from_ac(ac_id: str) -> str:
    """Best-effort derivation of a parent requirement id from an AC id.

    If ``ac_id`` follows the pattern ``AC-NNN`` we map it to ``REQ-NNN``.
    Otherwise we return ``global`` as a catch-all.
    """
    normalized = ac_id.upper().strip()
    if normalized.startswith("AC-"):
        suffix = normalized[3:]
        return f"REQ-{suffix}"
    return "global"


# ── Merge ────────────────────────────────────────────────────────────────────


def _merge_engineering_results(
    results: list[GraphExecutionResult],
) -> dict[str, Any]:
    """Merge per-agent execution results into a unified engineering plan.

    Extracts sub-artifact dicts from each agent's result, tags them with
    ``_source_specialist``, then delegates to
    :func:`merge_engineering_plan_artifacts` for deduplication, conflict
    resolution, and schema validation.

    Parameters
    ----------
    results:
        Per-agent execution results from the graph executor.

    Returns
    -------
    dict[str, Any]
        The merged, schema-validated engineering plan artifact dict.
    """
    sub_artifacts: list[dict[str, Any]] = []

    for r in results:
        if not r.success:
            logger.warning(
                "Skipping failed agent '%s' in engineering-plan merge: %s",
                r.task_id,
                r.error,
            )
            continue

        artifact = _extract_sub_artifact(r)
        if artifact is not None:
            artifact["_source_specialist"] = r.task_id
            sub_artifacts.append(artifact)

    if not sub_artifacts:
        logger.warning(
            "No successful sub-artifacts to merge for engineering-plan phase; "
            "returning minimal fallback artifact"
        )
        return {
            "strategy": "No sub-plans were produced — all agents failed or returned empty results.",
            "implementation_order": [
                {
                    "phase": "Phase 0",
                    "description": "Fallback — no sub-plans available",
                    "tasks": [],
                    "dependencies": [],
                }
            ],
            "risk_areas": [],
            "testing_strategy": "No testing strategy produced.",
        }

    return merge_engineering_plan_artifacts(sub_artifacts)


def _extract_sub_artifact(result: GraphExecutionResult) -> dict[str, Any] | None:
    """Extract the engineering-plan sub-artifact dict from an agent result.

    The agent result may be:
    * A dict directly (ideal).
    * An ``AgentResult``-like object with an ``artifact`` or ``output`` attribute.
    * ``None`` or some other type (treated as missing).
    """
    payload = result.result

    if isinstance(payload, dict):
        return payload

    # AgentResult-style object
    if hasattr(payload, "artifact") and isinstance(payload.artifact, dict):
        return payload.artifact
    if hasattr(payload, "output") and isinstance(payload.output, dict):
        return payload.output

    logger.warning(
        "Could not extract sub-artifact from agent '%s' result (type=%s)",
        result.task_id,
        type(payload).__name__,
    )
    return None
