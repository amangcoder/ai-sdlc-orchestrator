"""Parallel fixer dispatcher — fans out independent fix clusters to isolated worktrees.

Orchestrates the full lifecycle of parallel fixer agents:

1. Creates one git worktree per issue cluster (in parallel).
2. Builds one :class:`AgentInvocation` per cluster, with ``cwd`` set to the
   worktree path for isolated execution.
3. Dispatches all invocations via :func:`invoke_agents_parallel` with bounded
   concurrency (``max_parallel_fixers``).
4. Merges successful worktrees sequentially — merge conflicts are captured as
   non-fatal warnings (never raised).
5. Cleans up **all** worktrees regardless of outcome.
6. Returns a :class:`ParallelFixerResult` summarising the dispatch round.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from orchestrator.agents import (
    AgentInvocation,
    AgentResult,
    _cleanup_worktree_async,
    _create_worktree_async,
    _merge_worktree_async,
    invoke_agents_parallel,
)
from orchestrator.fixer.issue_clusterer import IssueCluster

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public result type
# ---------------------------------------------------------------------------

@dataclass
class ParallelFixerResult:
    """Summary of a parallel fixer dispatch round.

    Attributes:
        clusters_dispatched: Number of clusters that were dispatched.
        agents_succeeded:    List of cluster IDs whose agents succeeded.
        agents_failed:       List of cluster IDs whose agents failed.
        total_cost_usd:      Aggregate cost across all agent invocations.
        merge_warnings:      Non-fatal merge conflict messages.
    """

    clusters_dispatched: int = 0
    agents_succeeded: list[str] = field(default_factory=list)
    agents_failed: list[str] = field(default_factory=list)
    total_cost_usd: float = 0.0
    merge_warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def dispatch_parallel_fixers(
    clusters: list[IssueCluster],
    config: Any,
    project_root: Path,
    workspace: Path,
    state: Any,
    prompt_builder: Callable[[IssueCluster], str],
    run_logger: Any,
    global_max: int = 999,
) -> ParallelFixerResult:
    """Fan out independent fix clusters to parallel agents in isolated worktrees.

    Args:
        clusters:       Independent issue clusters to dispatch.
        config:         :class:`FixerConfig` (or compatible) — must expose
                        ``max_parallel_fixers``.
        project_root:   Path to the git project root.
        workspace:      Workspace directory (passed to agent invocations).
        state:          :class:`RunState` — used for telemetry recording.
        prompt_builder: ``(cluster) -> str`` callback that builds the fixer
                        prompt scoped to a single cluster.
        run_logger:     Logger / reporter for structured run output.

    Returns:
        A :class:`ParallelFixerResult` with dispatch outcomes.
    """
    if not clusters:
        return ParallelFixerResult()

    short_run_id = uuid.uuid4().hex[:8]

    # ------------------------------------------------------------------
    # 1. Create one worktree per cluster in parallel
    # ------------------------------------------------------------------
    creation_results = await asyncio.gather(
        *[
            _create_worktree_async(
                project_root,
                f"fixer-cluster-{c.cluster_id}-{short_run_id}",
            )
            for c in clusters
        ],
        return_exceptions=True,
    )

    # Map cluster_id -> (worktree_dir, branch_name); skip failed creations
    worktree_map: dict[str, tuple[Path, str]] = {}
    creation_failed: list[str] = []
    for cluster, creation_result in zip(clusters, creation_results):
        if isinstance(creation_result, Exception):
            logger.warning(
                "Worktree creation failed for cluster %s: %s",
                cluster.cluster_id,
                creation_result,
            )
            creation_failed.append(cluster.cluster_id)
        else:
            wt_dir, branch = creation_result
            worktree_map[cluster.cluster_id] = (wt_dir, branch)

    # ------------------------------------------------------------------
    # 2. Build one AgentInvocation per cluster
    # ------------------------------------------------------------------
    invocations: list[AgentInvocation] = []
    dispatched_clusters: list[IssueCluster] = []
    for cluster in clusters:
        if cluster.cluster_id not in worktree_map:
            continue
        wt_dir, _branch = worktree_map[cluster.cluster_id]
        invocations.append(
            AgentInvocation(
                agent_name="fixer",
                prompt=prompt_builder(cluster),
                project_root=str(wt_dir),
                workspace_dir=str(workspace),
                display_name=f"fixer-cluster-{cluster.cluster_id}",
            )
        )
        dispatched_clusters.append(cluster)

    # ------------------------------------------------------------------
    # 3. Dispatch all agents in parallel (bounded concurrency)
    # ------------------------------------------------------------------
    max_concurrent = min(len(dispatched_clusters), getattr(config, "max_parallel_fixers", 5), global_max)

    logger.info(
        "Dispatching %d parallel fixer agents (max_concurrent=%d)",
        len(dispatched_clusters),
        max_concurrent,
    )

    results: list[AgentResult] = await invoke_agents_parallel(
        invocations, max_concurrent=max_concurrent,
    )

    # ------------------------------------------------------------------
    # 4. Sequential merge for successful agents; capture merge warnings
    # ------------------------------------------------------------------
    agents_succeeded: list[str] = []
    agents_failed: list[str] = []
    merge_warnings: list[str] = []

    for cluster, result in zip(dispatched_clusters, results):
        cid = cluster.cluster_id
        _wt_dir, branch = worktree_map[cid]

        if not result.success:
            agents_failed.append(cid)
            logger.warning(
                "Fixer agent for cluster %s failed: %s",
                cid,
                result.error or "unknown error",
            )
            continue

        # Merge the successful agent's worktree
        try:
            await _merge_worktree_async(project_root, branch)
            agents_succeeded.append(cid)
            logger.info("Merged worktree for cluster %s (branch %s)", cid, branch)
        except Exception as exc:
            merge_warnings.append(
                f"Merge failed for cluster {cid} (branch {branch}): {exc}"
            )
            agents_failed.append(cid)
            logger.warning(
                "Merge conflict for cluster %s: %s", cid, exc,
            )

    # ------------------------------------------------------------------
    # 5. Cleanup ALL worktrees regardless of outcome
    # ------------------------------------------------------------------
    cleanup_tasks = [
        _cleanup_worktree_async(project_root, wt_dir, branch)
        for wt_dir, branch in worktree_map.values()
    ]
    await asyncio.gather(*cleanup_tasks, return_exceptions=True)

    # ------------------------------------------------------------------
    # 6. Build and return result
    # ------------------------------------------------------------------
    total_cost = sum(r.cost_usd for r in results)

    result = ParallelFixerResult(
        clusters_dispatched=len(dispatched_clusters),
        agents_succeeded=agents_succeeded,
        agents_failed=agents_failed + creation_failed,
        total_cost_usd=total_cost,
        merge_warnings=merge_warnings,
    )

    logger.info(
        "Parallel fixer round complete: %d dispatched, %d succeeded, %d failed, $%.4f total cost",
        result.clusters_dispatched,
        len(result.agents_succeeded),
        len(result.agents_failed),
        result.total_cost_usd,
    )

    return result
