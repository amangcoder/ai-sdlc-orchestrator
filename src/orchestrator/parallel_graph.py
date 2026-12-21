"""Reusable DAG-based parallel task execution engine.

Provides topological sort (Kahn's algorithm), cycle detection, wave-based
scheduling with ``asyncio.TaskGroup`` (Python 3.11+), configurable semaphore
concurrency, and failure propagation — cancelling transitive dependents while
allowing independent tasks to proceed.

**Zero orchestrator-internal dependencies.**  This module is deliberately
isolated so it can be imported and tested without pulling in workflow_engine,
engine, models, or any other orchestrator subsystem.

Note: Fan-out phases intentionally run from the orchestrator cwd (no worktree)
so they share ``./.claude-flow/memory.db``.  Worktree-isolated engineer memory
sharing is out of scope — track as a follow-up.
"""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable


# ── Data classes ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class GraphNode:
    """A single node in the execution DAG."""

    task_id: str
    payload: Any = None
    depends_on: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class GraphExecutionResult:
    """Outcome of executing a single node."""

    task_id: str
    success: bool
    result: Any = None
    error: str | None = None
    duration_ms: float = 0.0


# ── Errors ────────────────────────────────────────────────────────────────────


class CycleDetectedError(Exception):
    """Raised when the dependency graph contains a cycle.

    The ``cycle_path`` attribute holds the list of task_ids forming the cycle
    (e.g. ``["A", "B", "C", "A"]``).
    """

    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = cycle_path
        super().__init__(
            f"Cycle detected in dependency graph: {' → '.join(cycle_path)}"
        )


# ── Executor ──────────────────────────────────────────────────────────────────


class ParallelGraphExecutor:
    """Execute a DAG of :class:`GraphNode` in topological waves.

    Parameters
    ----------
    nodes:
        The full set of graph nodes.  ``depends_on`` values must reference
        ``task_id`` values within this same list.
    execute_fn:
        An async callable invoked for each node.  Receives the
        :class:`GraphNode` and must return a result value (or raise).
    max_concurrency:
        Maximum number of nodes executing concurrently within a single wave
        (enforced via ``asyncio.Semaphore``).
    on_wave_start:
        Optional async callback fired at the beginning of each wave.
        Receives ``(wave_number, nodes_in_wave)``.  Wave numbers are 0-based.
    """

    def __init__(
        self,
        nodes: list[GraphNode],
        execute_fn: Callable[[GraphNode], Awaitable[Any]],
        max_concurrency: int = 5,
        on_wave_start: (
            Callable[[int, list[GraphNode]], Awaitable[None]] | None
        ) = None,
    ) -> None:
        self._nodes = nodes
        self._node_map: dict[str, GraphNode] = {n.task_id: n for n in nodes}
        self._execute_fn = execute_fn
        self._max_concurrency = max_concurrency
        self._on_wave_start = on_wave_start

        # Pre-validate: all depends_on references must exist
        all_ids = set(self._node_map)
        for node in nodes:
            unknown = set(node.depends_on) - all_ids
            if unknown:
                raise ValueError(
                    f"Node '{node.task_id}' depends on unknown node(s): "
                    f"{', '.join(sorted(unknown))}"
                )

    # ── Public API ────────────────────────────────────────────────────────

    def detect_cycles(self) -> list[str] | None:
        """Return the cycle path if a cycle exists, else ``None``.

        Uses DFS colouring (WHITE/GREY/BLACK) so the returned path shows the
        actual cycle rather than just "there is one".
        """
        WHITE, GREY, BLACK = 0, 1, 2
        colour: dict[str, int] = {tid: WHITE for tid in self._node_map}
        parent: dict[str, str | None] = {tid: None for tid in self._node_map}

        def _dfs(tid: str) -> list[str] | None:
            colour[tid] = GREY
            for dep in self._node_map[tid].depends_on:
                if colour[dep] == GREY:
                    # Reconstruct cycle path
                    path = [dep, tid]
                    cur = tid
                    while parent[cur] is not None and parent[cur] != dep:
                        cur = parent[cur]  # type: ignore[assignment]
                        path.append(cur)
                    path.append(dep)
                    path.reverse()
                    return path
                if colour[dep] == WHITE:
                    parent[dep] = tid
                    cycle = _dfs(dep)
                    if cycle is not None:
                        return cycle
            colour[tid] = BLACK
            return None

        for tid in self._node_map:
            if colour[tid] == WHITE:
                cycle = _dfs(tid)
                if cycle is not None:
                    return cycle
        return None

    def topological_sort(self) -> list[list[GraphNode]]:
        """Return nodes grouped into topological *waves* (Kahn's algorithm).

        Each wave is a list of nodes whose dependencies have all been
        satisfied by previous waves.  Raises :class:`CycleDetectedError` if
        the graph contains a cycle.
        """
        cycle = self.detect_cycles()
        if cycle is not None:
            raise CycleDetectedError(cycle)

        in_degree: dict[str, int] = {tid: 0 for tid in self._node_map}
        dependents: dict[str, list[str]] = defaultdict(list)

        for node in self._nodes:
            for dep in node.depends_on:
                dependents[dep].append(node.task_id)
                in_degree[node.task_id] += 1

        queue: deque[str] = deque(
            tid for tid, deg in in_degree.items() if deg == 0
        )

        waves: list[list[GraphNode]] = []
        while queue:
            wave_ids = list(queue)
            queue.clear()
            wave = [self._node_map[tid] for tid in wave_ids]
            waves.append(wave)
            for tid in wave_ids:
                for dep_tid in dependents[tid]:
                    in_degree[dep_tid] -= 1
                    if in_degree[dep_tid] == 0:
                        queue.append(dep_tid)

        return waves

    async def execute(self) -> list[GraphExecutionResult]:
        """Run the full DAG, returning a result for every node.

        Execution proceeds wave-by-wave.  Within a wave, up to
        ``max_concurrency`` nodes run concurrently.  If a node fails, all
        of its transitive dependents are marked as cancelled (with a failure
        reason), while independent nodes continue.
        """
        waves = self.topological_sort()  # also validates acyclicity

        results: dict[str, GraphExecutionResult] = {}
        failed_ids: set[str] = set()
        sem = asyncio.Semaphore(self._max_concurrency)

        # Pre-compute transitive dependents for failure propagation
        dependents_map: dict[str, list[str]] = defaultdict(list)
        for node in self._nodes:
            for dep in node.depends_on:
                dependents_map[dep].append(node.task_id)

        def _transitive_dependents(start: str) -> set[str]:
            """BFS to find all transitive dependents of *start*."""
            visited: set[str] = set()
            q: deque[str] = deque(dependents_map[start])
            while q:
                cur = q.popleft()
                if cur in visited:
                    continue
                visited.add(cur)
                q.extend(dependents_map[cur])
            return visited

        # Define _run_node once, above the wave loop.  It closes over
        # results, failed_ids, sem, and _transitive_dependents — all of
        # which are shared state across every wave, so there is no need
        # to redefine the function on each iteration.
        async def _run_node(node: GraphNode) -> None:
            # If this node has been marked as cancelled due to upstream
            # failure, record that and skip execution.
            if node.task_id in failed_ids:
                results[node.task_id] = GraphExecutionResult(
                    task_id=node.task_id,
                    success=False,
                    error=(
                        f"Cancelled: upstream dependency failed"
                    ),
                )
                return

            async with sem:
                t0 = time.monotonic()
                try:
                    res = await self._execute_fn(node)
                    elapsed = (time.monotonic() - t0) * 1000
                    results[node.task_id] = GraphExecutionResult(
                        task_id=node.task_id,
                        success=True,
                        result=res,
                        duration_ms=elapsed,
                    )
                except Exception as exc:
                    elapsed = (time.monotonic() - t0) * 1000
                    results[node.task_id] = GraphExecutionResult(
                        task_id=node.task_id,
                        success=False,
                        error=str(exc),
                        duration_ms=elapsed,
                    )
                    # Mark all transitive dependents as failed
                    failed_ids.update(
                        _transitive_dependents(node.task_id)
                    )

        for wave_idx, wave in enumerate(waves):
            if self._on_wave_start is not None:
                await self._on_wave_start(wave_idx, wave)

            async with asyncio.TaskGroup() as tg:
                for node in wave:
                    tg.create_task(_run_node(node))

        # Return results in the original node order
        return [results[n.task_id] for n in self._nodes]
