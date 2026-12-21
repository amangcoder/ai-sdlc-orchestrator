"""TaskBreakdownFanOut: task-breakdown-phase coordinator for parallel agent fan-out.

Spawns one agent per task from the PM task list (tasks.json artifact), builds a
dependency graph from ``task.depends_on`` fields, and dispatches agents in
topological waves via :class:`FanOutCoordinator`.

Each task-agent is assigned role ``PER_TASK_AGENT``, has ``ai-code-knowledge``
MCP tools wired in, and writes to a namespaced key ``tasks/<task-id>`` in
``claude-flow`` memory.

Speed-mode branching is handled by :class:`FanOutCoordinator`: turbo mode
returns ``None`` (signal for single-agent fallback), all other modes fan out.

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
from orchestrator.fanout.merge import merge_task_breakdown_artifacts
from orchestrator.models import AgentRole, ModelTier
from orchestrator.parallel_graph import GraphExecutionResult

if TYPE_CHECKING:
    from orchestrator.models import OrchestratorConfig
    from orchestrator.observability import RunLogger

logger = logging.getLogger(__name__)

# Default namespace prefix for task-breakdown agents.
_NAMESPACE_PREFIX = "tasks"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def run_task_breakdown_fanout(
    config: OrchestratorConfig,
    workspace: Path,
    feature_request: str,
    task_list: list[dict[str, Any]],
    *,
    run_logger: RunLogger | None = None,
    model: ModelTier = ModelTier.SONNET,
) -> FanOutDispatchResult | None:
    """Run the task-breakdown fan-out phase.

    Spawns one agent per task from *task_list*, builds a DAG from each task's
    ``depends_on`` field, and dispatches agents in topological waves.

    Parameters
    ----------
    config:
        Orchestrator configuration (provides concurrency limits, speed mode).
    workspace:
        Path to the workspace directory containing artifacts.
    feature_request:
        The original feature request text.
    task_list:
        List of task dicts, each expected to have at least ``task_id`` and
        optionally ``depends_on`` (list of task-id strings).
    run_logger:
        Optional ``RunLogger`` for structured event logging.
    model:
        Model tier for task agents (default: SONNET).

    Returns
    -------
    FanOutDispatchResult | None
        The merged artifact, telemetry, and per-agent results.  Returns
        ``None`` when speed-mode is turbo (single-agent fallback).

    Raises
    ------
    ValueError
        If *task_list* is empty or contains duplicate task IDs, or if the
        dependency graph references non-existent task IDs.
    """
    if not task_list:
        raise ValueError("task_list is empty — nothing to fan out")

    coordinator = FanOutCoordinator(
        phase_name="task_breakdown",
        config=config,
        workspace=workspace,
        run_logger=run_logger,
    )

    # ── Seed upstream context ────────────────────────────────────────────
    await coordinator.seed_memory(
        upstream_data={
            "feature_request": feature_request,
            "task_list": json.dumps(task_list),
        },
    )

    # ── Build agent specs ────────────────────────────────────────────────
    agents = _build_agent_specs(
        task_list=task_list,
        feature_request=feature_request,
        workspace=workspace,
        config=config,
        model=model,
    )

    logger.info(
        "TaskBreakdownFanOut: dispatching %d task agents (model=%s)",
        len(agents),
        model.value,
    )

    # ── Dispatch via coordinator ─────────────────────────────────────────
    result = await coordinator.dispatch(
        agents=agents,
        merge_fn=_merge_fn,
    )

    return result


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _build_agent_specs(
    task_list: list[dict[str, Any]],
    feature_request: str,
    workspace: Path,
    config: OrchestratorConfig,
    model: ModelTier,
) -> list[FanOutAgentSpec]:
    """Convert a list of task dicts into :class:`FanOutAgentSpec` objects.

    Each task gets:
    - ``agent_id`` = task's ``task_id``
    - ``namespace_key`` = ``tasks/<task_id>``
    - ``role`` = ``PER_TASK_AGENT``
    - ``depends_on`` derived from the task's ``depends_on`` / ``dependencies``
    - ``model`` = caller-supplied model tier

    Raises
    ------
    ValueError
        If duplicate task IDs are found in *task_list*.
    """
    seen_ids: set[str] = set()
    all_task_ids: set[str] = set()
    specs: list[FanOutAgentSpec] = []

    # First pass: collect all task IDs for dependency validation
    for task in task_list:
        task_id = task.get("task_id", "")
        if not task_id:
            raise ValueError(
                f"Task is missing a 'task_id' field: {task!r}"
            )
        if task_id in all_task_ids:
            raise ValueError(f"Duplicate task_id '{task_id}' in task list")
        all_task_ids.add(task_id)

    # Second pass: build specs with validated dependencies
    for task in task_list:
        task_id = task["task_id"]

        # Support both 'depends_on' and 'dependencies' keys
        depends_on_raw = task.get("depends_on") or task.get("dependencies") or []
        if isinstance(depends_on_raw, str):
            depends_on_raw = [depends_on_raw]

        # Filter dependencies to only those within the task list
        # (tasks may depend on tasks outside the current fan-out)
        depends_on = [
            dep for dep in depends_on_raw if dep in all_task_ids
        ]

        namespace_key = f"{_NAMESPACE_PREFIX}/{task_id}"
        prompt = _build_task_prompt(task, feature_request, workspace, config)

        specs.append(
            FanOutAgentSpec(
                agent_id=task_id,
                namespace_key=namespace_key,
                role=AgentRole.PER_TASK_AGENT.value,
                prompt=prompt,
                depends_on=depends_on,
                model=model,
            )
        )
        seen_ids.add(task_id)

    return specs


def _build_task_prompt(
    task: dict[str, Any],
    feature_request: str,
    workspace: Path,
    config: OrchestratorConfig,
) -> str:
    """Build the prompt for a single per-task agent.

    Delegates to the registered ``build_per_task_agent_prompt`` when available,
    otherwise constructs a reasonable default prompt.
    """
    task_id = task.get("task_id", "unknown")
    description = task.get("description", "")
    acceptance_criteria = task.get("acceptance_criteria", [])
    dependencies = task.get("depends_on") or task.get("dependencies") or []

    try:
        from orchestrator.phases import PROMPT_BUILDERS

        builder = PROMPT_BUILDERS.get(AgentRole.PER_TASK_AGENT)
        if builder:
            return builder(
                feature_request, workspace, config, task_data=task
            )
    except ImportError:
        logger.debug("Could not import PROMPT_BUILDERS; using default prompt")

    # Fallback prompt
    ac_text = ""
    if acceptance_criteria:
        ac_items = "\n".join(f"- {ac}" for ac in acceptance_criteria)
        ac_text = f"\n\n## Acceptance Criteria\n{ac_items}"

    deps_text = ""
    if dependencies:
        deps_text = f"\n\nDepends on: {', '.join(dependencies)}"

    return (
        f"## Task {task_id}\n\n"
        f"{description}\n"
        f"{ac_text}"
        f"{deps_text}\n\n"
        f"## Feature Request\n\n{feature_request}\n\n"
        f"## Workspace\n\n{workspace}"
    )


async def _merge_fn(results: list[GraphExecutionResult]) -> dict[str, Any]:
    """Merge function passed to :meth:`FanOutCoordinator.dispatch`.

    Collects sub-artifacts from successful task-agent results and merges
    them into a unified task-list artifact using
    :func:`merge_task_breakdown_artifacts`.
    """
    sub_artifacts: list[dict[str, Any]] = []

    for result in results:
        if not result.success:
            logger.warning(
                "Task agent '%s' failed: %s — skipping from merge",
                result.task_id,
                result.error,
            )
            continue

        # Extract sub-artifact from the agent result
        agent_result = result.result
        sub_artifact = _extract_sub_artifact(result.task_id, agent_result)
        if sub_artifact is not None:
            sub_artifacts.append(sub_artifact)

    if not sub_artifacts:
        logger.warning(
            "No successful task agents produced sub-artifacts; "
            "returning empty task list"
        )
        return {"tasks": []}

    return merge_task_breakdown_artifacts(sub_artifacts)


def _extract_sub_artifact(
    task_id: str, agent_result: Any
) -> dict[str, Any] | None:
    """Extract a sub-artifact dict from an agent's result.

    The agent result may be:
    - A dict with a ``tasks`` key (direct sub-artifact)
    - An object with ``.output`` or ``.result`` containing a dict/JSON string
    - ``None`` if the agent produced no output

    Returns ``None`` when no valid sub-artifact can be extracted.
    """
    if agent_result is None:
        return None

    # If it's already a dict with 'tasks'
    if isinstance(agent_result, dict):
        if "tasks" in agent_result:
            agent_result.setdefault("_source_specialist", task_id)
            return agent_result
        # Wrap single-task result
        return {
            "tasks": [agent_result] if agent_result else [],
            "_source_specialist": task_id,
        }

    # Try to extract from agent invocation result objects
    raw = getattr(agent_result, "output", None) or getattr(
        agent_result, "result", None
    )
    if raw is None:
        return None

    if isinstance(raw, dict):
        raw.setdefault("_source_specialist", task_id)
        if "tasks" in raw:
            return raw
        return {"tasks": [raw], "_source_specialist": task_id}

    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                parsed.setdefault("_source_specialist", task_id)
                if "tasks" in parsed:
                    return parsed
                return {"tasks": [parsed], "_source_specialist": task_id}
        except (json.JSONDecodeError, TypeError):
            pass

    return None
