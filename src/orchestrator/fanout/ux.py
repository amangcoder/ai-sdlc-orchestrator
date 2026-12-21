"""UXFanOut: UX-phase coordinator that spawns one UX agent per requirement.

Each agent shares context via claude-flow memory, has ai-code-knowledge tools
enabled so it can reference existing design patterns in the codebase, and
produces a UX sub-artifact.  A merge step combines all sub-artifacts into
the single ``ux.json`` artifact downstream phases expect.

This is the final fan-out phase implementation and demonstrates
knowledge-aware agent execution.

Note: Fan-out phases intentionally run from the orchestrator cwd (no worktree)
so they share ``./.claude-flow/memory.db``.  Worktree-isolated engineer memory
sharing is out of scope — track as a follow-up.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
    FanOutDispatchResult,
)
from orchestrator.fanout.merge import merge_ux_artifacts
from orchestrator.models import AgentRole, ModelTier

if TYPE_CHECKING:
    from orchestrator.models import OrchestratorConfig
    from orchestrator.observability import RunLogger
    from orchestrator.parallel_graph import GraphExecutionResult

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

_PHASE_NAME = "ux"
_NAMESPACE_PREFIX = "ux/req"


# ── Prompt template ──────────────────────────────────────────────────────────

_UX_AGENT_PROMPT_TEMPLATE = """\
You are a senior UX specialist working on the UX specification for a single \
requirement.  Your goal is to produce a JSON UX sub-artifact that can be \
merged with other requirement-level UX sub-artifacts into a unified ux.json.

## Your Requirement

ID: {req_id}
Description: {req_description}
Priority: {req_priority}

## Feature Request Context

{feature_request}

## Full PRD Requirements (for cross-referencing)

{prd_requirements_summary}

## Output Format

Return a **single JSON object** with the following structure:

```json
{{
  "_source_specialist": "{agent_id}",
  "flows": [
    {{
      "id": "FLOW-<number>",
      "name": "<flow name>",
      "entry_point": "<where the user enters this flow>",
      "requirements": ["{req_id}"],
      "steps": [
        {{"step": 1, "action": "<user action>", "ui_response": "<system response>"}}
      ],
      "alternate_flows": [
        {{"trigger": "<condition>", "response": "<alternate behavior>"}}
      ]
    }}
  ],
  "components": [
    {{
      "name": "<ComponentName>",
      "type": "container|presentational|shared",
      "responsibility": "<what it does>",
      "states": {{"default": "<desc>", "loading": "<desc>"}},
      "children": ["<ChildComponent>"]
    }}
  ],
  "responsive_behavior": {{
    "mobile": "<behavior on mobile>",
    "tablet": "<behavior on tablet>",
    "desktop": "<behavior on desktop>"
  }}
}}
```

Use the ai-code-knowledge MCP tools to reference existing design patterns, \
components, and UX conventions in the codebase.  Ensure your flows and \
components are consistent with the project's established patterns.

Write your memory entries under namespace key: `{namespace_key}`
"""


# ── Public API ───────────────────────────────────────────────────────────────


async def run_ux_fanout(
    config: OrchestratorConfig,
    workspace: Path,
    feature_request: str,
    prd: dict[str, Any],
    *,
    run_logger: RunLogger | None = None,
) -> dict[str, Any] | None:
    """Execute UX fan-out: one UX agent per requirement in the PRD.

    Parameters
    ----------
    config:
        Orchestrator configuration (provides concurrency limits, speed mode).
    workspace:
        Path to the workspace directory containing artifacts.
    feature_request:
        The original feature request text.
    prd:
        The parsed PRD artifact dict (must contain a ``requirements`` list).
    run_logger:
        Optional ``RunLogger`` for structured event logging.

    Returns
    -------
    dict[str, Any] | None
        The merged UX artifact (``ux.json`` content), or ``None`` when
        speed_mode is turbo (signalling the caller to fall back to
        single-agent execution).

    Raises
    ------
    ValueError
        If the PRD has no requirements.
    """
    requirements = _extract_requirements(prd)
    if not requirements:
        raise ValueError(
            "Cannot run UX fan-out: PRD contains no requirements"
        )

    logger.info(
        "Starting UX fan-out for %d requirements", len(requirements)
    )

    coordinator = FanOutCoordinator(
        phase_name=_PHASE_NAME,
        config=config,
        workspace=workspace,
        run_logger=run_logger,
    )

    # ── Seed upstream context ─────────────────────────────────────────────
    prd_requirements_summary = _build_requirements_summary(requirements)
    await coordinator.seed_memory(
        {
            "feature_request": feature_request,
            "prd_requirements": prd_requirements_summary,
            "prd_goals": json.dumps(prd.get("goals", [])),
        }
    )

    # ── Build agent specs ─────────────────────────────────────────────────
    agents = _build_agent_specs(
        requirements=requirements,
        feature_request=feature_request,
        prd_requirements_summary=prd_requirements_summary,
    )

    logger.info(
        "Dispatching %d UX agents (all in single wave — no dependencies)",
        len(agents),
    )

    # ── Dispatch with merge ───────────────────────────────────────────────
    result = await coordinator.dispatch(
        agents=agents,
        merge_fn=_merge_fn,
    )

    if result is None:
        # turbo mode — caller falls back to single agent
        return None

    return result.artifact


# ── Internal helpers ─────────────────────────────────────────────────────────


def _extract_requirements(prd: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract the requirements list from a PRD artifact.

    Attempts to extract requirements from the standard ``requirements`` key.
    If not found or empty, falls back to top-level ``acceptance_criteria``
    (though for UX phase, this should rarely occur).

    Args:
        prd: The PRD artifact dict.

    Returns:
        List of requirement dicts, each with at least an 'id' field.
        Returns empty list if no requirements or acceptance_criteria found.
    """
    # Try standard requirements key first
    reqs = prd.get("requirements")
    if isinstance(reqs, list) and reqs:
        return reqs

    # Fallback to acceptance_criteria if requirements missing/empty
    # (edge case for PRD formats where requirements are expressed as ACs)
    acs = prd.get("acceptance_criteria")
    if isinstance(acs, list) and acs:
        logger.warning(
            "PRD has no 'requirements' key; falling back to 'acceptance_criteria' "
            "as requirements source. This may indicate a non-standard PRD format."
        )
        return acs

    return []


def _build_requirements_summary(
    requirements: list[dict[str, Any]],
) -> str:
    """Build a concise textual summary of all requirements for agent context."""
    lines: list[str] = []
    for req in requirements:
        req_id = req.get("id", "???")
        desc = req.get("description", "No description")
        priority = req.get("priority", "unknown")
        lines.append(f"- [{req_id}] ({priority}) {desc}")
    return "\n".join(lines)


def _build_agent_specs(
    *,
    requirements: list[dict[str, Any]],
    feature_request: str,
    prd_requirements_summary: str,
) -> list[FanOutAgentSpec]:
    """Create one FanOutAgentSpec per requirement.

    All agents are independent — no inter-agent dependencies, so they all
    execute in a single parallel wave.
    """
    agents: list[FanOutAgentSpec] = []

    for req in requirements:
        req_id = req.get("id", "UNKNOWN")
        # Sanitise the requirement ID for use as agent-id component
        safe_id = req_id.lower().replace(" ", "-")
        agent_id = f"ux-{safe_id}"
        namespace_key = f"{_NAMESPACE_PREFIX}-{safe_id}"

        prompt = _UX_AGENT_PROMPT_TEMPLATE.format(
            req_id=req_id,
            req_description=req.get("description", "No description provided"),
            req_priority=req.get("priority", "unknown"),
            feature_request=feature_request,
            prd_requirements_summary=prd_requirements_summary,
            agent_id=agent_id,
            namespace_key=namespace_key,
        )

        agents.append(
            FanOutAgentSpec(
                agent_id=agent_id,
                namespace_key=namespace_key,
                role=AgentRole.PER_REQUIREMENT_UX_AGENT.value,
                prompt=prompt,
                depends_on=[],  # No inter-agent dependencies
                model=ModelTier.SONNET,
            )
        )

    return agents


async def _merge_fn(results: list[GraphExecutionResult]) -> dict[str, Any]:
    """Merge callback for FanOutCoordinator.dispatch.

    Extracts per-agent UX sub-artifacts from the execution results and
    delegates to :func:`merge_ux_artifacts` for deduplication, conflict
    resolution, and schema validation.
    """
    sub_artifacts: list[dict[str, Any]] = []

    for result in results:
        if not result.success:
            logger.warning(
                "Skipping failed UX agent '%s': %s",
                result.task_id,
                result.error,
            )
            continue

        artifact = _extract_sub_artifact(result)
        if artifact is not None:
            sub_artifacts.append(artifact)
        else:
            logger.warning(
                "UX agent '%s' returned no parseable sub-artifact",
                result.task_id,
            )

    if not sub_artifacts:
        raise ValueError(
            "UX merge failed: no successful sub-artifacts to merge"
        )

    return merge_ux_artifacts(sub_artifacts)


def _extract_sub_artifact(
    result: GraphExecutionResult,
) -> dict[str, Any] | None:
    """Extract a UX sub-artifact dict from an agent execution result.

    The agent may return the artifact as:
    - A dict directly in ``result.result``
    - An ``AgentResult`` object with ``.output`` containing JSON text
    - A JSON string in ``result.result``
    """
    raw = result.result

    # If the result is an agent invocation object, get its output
    if hasattr(raw, "output"):
        raw = raw.output
    if hasattr(raw, "result"):
        raw = raw.result

    if isinstance(raw, dict):
        return raw

    if isinstance(raw, str):
        # Try to extract JSON from the string
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass

        # Try to find JSON block in markdown-formatted output
        json_start = raw.find("{")
        json_end = raw.rfind("}")
        if json_start != -1 and json_end != -1 and json_end > json_start:
            try:
                parsed = json.loads(raw[json_start : json_end + 1])
                if isinstance(parsed, dict):
                    return parsed
            except (json.JSONDecodeError, TypeError):
                pass

    return None
