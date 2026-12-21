"""Unit tests for src/orchestrator/parallel_graph.py.

All tests are pure in-memory — no network, no file-system side-effects, no
orchestrator-core imports beyond the module under test.

Covers:
- AC: Topological sort for linear chain (A→B→C), diamond (A→[B,D]→C), single node
- AC: Cycle detection raises CycleDetectedError with full cycle path
- AC: Failure propagation — upstream failure cancels dependents, independents succeed
- AC: Semaphore enforces max_concurrency
- AC: on_wave_start callback fires per wave with wave number and node list
- AC: execute() returns GraphExecutionResult with task_ids, success, duration_ms
- Edge: unknown dependency raises ValueError at construction time
- Edge: empty graph executes and returns empty list
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from orchestrator.parallel_graph import (
    CycleDetectedError,
    GraphExecutionResult,
    GraphNode,
    ParallelGraphExecutor,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


async def _noop_exec(node: GraphNode) -> str:
    """Trivial executor that just returns the task_id."""
    return node.task_id


async def _slow_exec(node: GraphNode) -> str:
    """Executor that sleeps briefly so we can measure concurrency."""
    await asyncio.sleep(0.05)
    return node.task_id


def _make_failing_exec(fail_ids: set[str]):
    """Return an executor that raises RuntimeError for specific task_ids."""

    async def _exec(node: GraphNode) -> str:
        if node.task_id in fail_ids:
            raise RuntimeError(f"{node.task_id} exploded")
        return node.task_id

    return _exec


# ── Topological sort ──────────────────────────────────────────────────────────


class TestTopologicalSort:
    """Kahn's algorithm wave decomposition."""

    def test_single_node(self):
        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        waves = executor.topological_sort()
        assert len(waves) == 1
        assert [n.task_id for n in waves[0]] == ["A"]

    def test_linear_chain_a_b_c(self):
        """A → B → C should produce three waves of one node each."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        waves = executor.topological_sort()
        assert len(waves) == 3
        assert waves[0][0].task_id == "A"
        assert waves[1][0].task_id == "B"
        assert waves[2][0].task_id == "C"

    def test_diamond_a_bd_c(self):
        """Diamond: A → [B, D] → C  should produce three waves."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="D", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B", "D"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        waves = executor.topological_sort()
        assert len(waves) == 3
        # Wave 0: A
        assert [n.task_id for n in waves[0]] == ["A"]
        # Wave 1: B and D in any order
        wave1_ids = sorted(n.task_id for n in waves[1])
        assert wave1_ids == ["B", "D"]
        # Wave 2: C
        assert [n.task_id for n in waves[2]] == ["C"]

    def test_independent_nodes_single_wave(self):
        """Three independent nodes should all appear in wave 0."""
        nodes = [
            GraphNode(task_id="X"),
            GraphNode(task_id="Y"),
            GraphNode(task_id="Z"),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        waves = executor.topological_sort()
        assert len(waves) == 1
        assert sorted(n.task_id for n in waves[0]) == ["X", "Y", "Z"]

    def test_empty_graph(self):
        executor = ParallelGraphExecutor([], _noop_exec)
        waves = executor.topological_sort()
        assert waves == []


# ── Cycle detection ───────────────────────────────────────────────────────────


class TestCycleDetection:
    """detect_cycles() and CycleDetectedError."""

    def test_simple_cycle_a_b_c_a(self):
        nodes = [
            GraphNode(task_id="A", depends_on=["C"]),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        cycle = executor.detect_cycles()
        assert cycle is not None
        # The cycle should contain all three nodes
        assert set(cycle[:-1]) == {"A", "B", "C"}
        # First and last element should be the same (cycle closed)
        assert cycle[0] == cycle[-1]

    def test_cycle_raises_on_topological_sort(self):
        nodes = [
            GraphNode(task_id="A", depends_on=["C"]),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        with pytest.raises(CycleDetectedError) as exc_info:
            executor.topological_sort()
        err = exc_info.value
        assert err.cycle_path[0] == err.cycle_path[-1]
        assert "Cycle detected" in str(err)

    @pytest.mark.asyncio
    async def test_cycle_raises_on_execute(self):
        """execute() also raises CycleDetectedError (via topological_sort)."""
        nodes = [
            GraphNode(task_id="A", depends_on=["B"]),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        with pytest.raises(CycleDetectedError):
            await executor.execute()

    def test_no_cycle_returns_none(self):
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        assert executor.detect_cycles() is None

    def test_self_loop_detected(self):
        nodes = [GraphNode(task_id="A", depends_on=["A"])]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        cycle = executor.detect_cycles()
        assert cycle is not None
        assert "A" in cycle

    def test_cycle_error_message_contains_path(self):
        nodes = [
            GraphNode(task_id="A", depends_on=["C"]),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        with pytest.raises(CycleDetectedError) as exc_info:
            executor.topological_sort()
        msg = str(exc_info.value)
        assert "→" in msg

    def test_cycle_error_has_cycle_path_attribute(self):
        """CycleDetectedError exposes cycle_path as a list of task_ids."""
        nodes = [
            GraphNode(task_id="X", depends_on=["Y"]),
            GraphNode(task_id="Y", depends_on=["X"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        with pytest.raises(CycleDetectedError) as exc_info:
            executor.topological_sort()
        assert isinstance(exc_info.value.cycle_path, list)
        assert len(exc_info.value.cycle_path) >= 3  # at least X, Y, X


# ── Failure propagation ──────────────────────────────────────────────────────


class TestFailurePropagation:
    """When a node fails, transitive dependents are cancelled but
    independent tasks still succeed."""

    @pytest.mark.asyncio
    async def test_diamond_b_fails_c_cancelled_d_succeeds(self):
        """Diamond A→[B,D]→C: B fails ⇒ C cancelled, D succeeds."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="D", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B", "D"]),
        ]

        exec_fn = _make_failing_exec({"B"})
        executor = ParallelGraphExecutor(nodes, exec_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        assert by_id["A"].success is True
        assert by_id["B"].success is False
        assert "B exploded" in (by_id["B"].error or "")
        assert by_id["D"].success is True
        assert by_id["C"].success is False
        assert "Cancelled" in (by_id["C"].error or "")

    @pytest.mark.asyncio
    async def test_linear_chain_middle_fails(self):
        """A→B→C: B fails ⇒ C cancelled, A succeeds."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]

        exec_fn = _make_failing_exec({"B"})
        executor = ParallelGraphExecutor(nodes, exec_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        assert by_id["A"].success is True
        assert by_id["B"].success is False
        assert by_id["C"].success is False
        assert "Cancelled" in (by_id["C"].error or "")

    @pytest.mark.asyncio
    async def test_independent_failure_does_not_affect_others(self):
        """Independent nodes: one fails, others succeed."""
        nodes = [
            GraphNode(task_id="X"),
            GraphNode(task_id="Y"),
            GraphNode(task_id="Z"),
        ]

        exec_fn = _make_failing_exec({"Y"})
        executor = ParallelGraphExecutor(nodes, exec_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        assert by_id["X"].success is True
        assert by_id["Y"].success is False
        assert by_id["Z"].success is True

    @pytest.mark.asyncio
    async def test_transitive_failure_propagation_deep_chain(self):
        """A→B→C→D: A fails ⇒ B, C, D all cancelled."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
            GraphNode(task_id="D", depends_on=["C"]),
        ]

        exec_fn = _make_failing_exec({"A"})
        executor = ParallelGraphExecutor(nodes, exec_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        assert by_id["A"].success is False
        assert by_id["B"].success is False
        assert by_id["C"].success is False
        assert by_id["D"].success is False
        # B, C, D should all be cancelled due to transitive dependency on A
        for tid in ("B", "C", "D"):
            assert "Cancelled" in (by_id[tid].error or "")

    @pytest.mark.asyncio
    async def test_cancelled_node_has_zero_duration(self):
        """Cancelled nodes should have duration_ms == 0 (never executed)."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]

        exec_fn = _make_failing_exec({"A"})
        executor = ParallelGraphExecutor(nodes, exec_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        assert by_id["B"].success is False
        assert by_id["B"].duration_ms == 0.0

    @pytest.mark.asyncio
    async def test_failed_node_error_contains_exception_message(self):
        """The error field of a failed node contains the exception string."""
        nodes = [GraphNode(task_id="A")]

        async def _raise(node: GraphNode) -> str:
            raise ValueError("bad input for A")

        executor = ParallelGraphExecutor(nodes, _raise)
        results = await executor.execute()
        assert results[0].success is False
        assert "bad input for A" in (results[0].error or "")

    @pytest.mark.asyncio
    async def test_ac004_fork_b_fails_c_cancelled_d_executes(self):
        """AC-004: DAG A→B→C and A→D (C depends only on B, not D).

        When B fails:
        - C (direct dependent of B) is cancelled with a failure reason
        - D (sibling of B, both in wave 1, dependent only on A) still executes

        This topology is distinct from the diamond (where C depends on B AND D).
        """
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),  # only depends on B
            GraphNode(task_id="D", depends_on=["A"]),  # sibling of B, independent of B
        ]

        exec_fn = _make_failing_exec({"B"})
        executor = ParallelGraphExecutor(nodes, exec_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        # A runs in wave 0, succeeds
        assert by_id["A"].success is True
        # B runs in wave 1, fails
        assert by_id["B"].success is False
        assert "B exploded" in (by_id["B"].error or "")
        # C is in wave 2 but is a transitive dependent of B → cancelled
        assert by_id["C"].success is False
        assert "Cancelled" in (by_id["C"].error or "")
        assert by_id["C"].duration_ms == 0.0
        # D runs in wave 1 alongside B, is NOT a dependent of B → succeeds
        assert by_id["D"].success is True


# ── Semaphore / max_concurrency ───────────────────────────────────────────────


class TestMaxConcurrency:
    """Semaphore enforcement."""

    @pytest.mark.asyncio
    async def test_max_concurrency_2_with_3_parallel_nodes(self):
        """With max_concurrency=2 and 3 independent nodes, at most 2 run
        at the same time."""
        concurrency_log: list[int] = []
        current = 0
        lock = asyncio.Lock()

        async def _track_exec(node: GraphNode) -> str:
            nonlocal current
            async with lock:
                current += 1
                concurrency_log.append(current)
            await asyncio.sleep(0.05)
            async with lock:
                current -= 1
            return node.task_id

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B"),
            GraphNode(task_id="C"),
        ]
        executor = ParallelGraphExecutor(
            nodes, _track_exec, max_concurrency=2
        )
        results = await executor.execute()

        assert all(r.success for r in results)
        assert max(concurrency_log) <= 2

    @pytest.mark.asyncio
    async def test_max_concurrency_1_forces_serial(self):
        """max_concurrency=1 means nodes run one at a time."""
        order: list[str] = []

        async def _serial_exec(node: GraphNode) -> str:
            order.append(node.task_id)
            await asyncio.sleep(0.01)
            return node.task_id

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B"),
            GraphNode(task_id="C"),
        ]
        executor = ParallelGraphExecutor(
            nodes, _serial_exec, max_concurrency=1
        )
        results = await executor.execute()
        assert all(r.success for r in results)
        assert len(order) == 3


# ── on_wave_start callback ───────────────────────────────────────────────────


class TestOnWaveStartCallback:
    """Verify the callback fires at the start of each wave."""

    @pytest.mark.asyncio
    async def test_callback_fires_per_wave(self):
        wave_log: list[tuple[int, list[str]]] = []

        async def _on_wave(wave_num: int, nodes: list[GraphNode]) -> None:
            wave_log.append((wave_num, [n.task_id for n in nodes]))

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]
        executor = ParallelGraphExecutor(
            nodes, _noop_exec, on_wave_start=_on_wave
        )
        await executor.execute()

        assert len(wave_log) == 3
        assert wave_log[0] == (0, ["A"])
        assert wave_log[1] == (1, ["B"])
        assert wave_log[2] == (2, ["C"])

    @pytest.mark.asyncio
    async def test_callback_receives_parallel_nodes(self):
        wave_log: list[tuple[int, list[str]]] = []

        async def _on_wave(wave_num: int, nodes: list[GraphNode]) -> None:
            wave_log.append((wave_num, sorted(n.task_id for n in nodes)))

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B"),
            GraphNode(task_id="C"),
        ]
        executor = ParallelGraphExecutor(
            nodes, _noop_exec, on_wave_start=_on_wave
        )
        await executor.execute()

        assert len(wave_log) == 1
        assert wave_log[0] == (0, ["A", "B", "C"])

    @pytest.mark.asyncio
    async def test_no_callback_is_fine(self):
        """Omitting on_wave_start should not raise."""
        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert results[0].success is True

    @pytest.mark.asyncio
    async def test_callback_uses_async_mock(self):
        """Verify on_wave_start works with AsyncMock for easy assertion."""
        mock_callback = AsyncMock()

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(
            nodes, _noop_exec, on_wave_start=mock_callback
        )
        await executor.execute()

        assert mock_callback.call_count == 2
        # Wave 0
        first_call = mock_callback.call_args_list[0]
        assert first_call[0][0] == 0  # wave_number
        assert [n.task_id for n in first_call[0][1]] == ["A"]
        # Wave 1
        second_call = mock_callback.call_args_list[1]
        assert second_call[0][0] == 1
        assert [n.task_id for n in second_call[0][1]] == ["B"]

    @pytest.mark.asyncio
    async def test_diamond_callback_wave_numbers(self):
        """Diamond A→[B,D]→C: wave 0=[A], wave 1=[B,D], wave 2=[C]."""
        wave_log: list[tuple[int, list[str]]] = []

        async def _on_wave(wave_num: int, nodes: list[GraphNode]) -> None:
            wave_log.append((wave_num, sorted(n.task_id for n in nodes)))

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="D", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B", "D"]),
        ]
        executor = ParallelGraphExecutor(
            nodes, _noop_exec, on_wave_start=_on_wave
        )
        await executor.execute()

        assert len(wave_log) == 3
        assert wave_log[0] == (0, ["A"])
        assert wave_log[1] == (1, ["B", "D"])
        assert wave_log[2] == (2, ["C"])


# ── execute() return shape ────────────────────────────────────────────────────


class TestExecuteReturnShape:
    """execute() returns a list of GraphExecutionResult matching every node."""

    @pytest.mark.asyncio
    async def test_single_node_returns_one_success_result(self):
        """AC: Single-node DAG — execute() returns 1 result with success=True."""
        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert len(results) == 1
        assert results[0].success is True
        assert results[0].task_id == "A"

    @pytest.mark.asyncio
    async def test_linear_chain_returns_3_results_all_success(self):
        """AC: Linear chain — execute() returns 3 results, all success=True."""
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert len(results) == 3
        assert all(r.success is True for r in results)

    @pytest.mark.asyncio
    async def test_returns_one_result_per_node(self):
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert len(results) == 2
        assert [r.task_id for r in results] == ["A", "B"]

    @pytest.mark.asyncio
    async def test_result_has_duration_ms(self):
        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert results[0].duration_ms >= 0

    @pytest.mark.asyncio
    async def test_result_preserves_return_value(self):
        async def _exec(node: GraphNode) -> dict:
            return {"id": node.task_id, "status": "done"}

        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _exec)
        results = await executor.execute()
        assert results[0].result == {"id": "A", "status": "done"}

    @pytest.mark.asyncio
    async def test_empty_graph_returns_empty_list(self):
        executor = ParallelGraphExecutor([], _noop_exec)
        results = await executor.execute()
        assert results == []

    @pytest.mark.asyncio
    async def test_result_order_matches_input_order(self):
        """Results are returned in the same order as the input nodes."""
        nodes = [
            GraphNode(task_id="C"),
            GraphNode(task_id="A"),
            GraphNode(task_id="B"),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert [r.task_id for r in results] == ["C", "A", "B"]

    @pytest.mark.asyncio
    async def test_successful_result_has_no_error(self):
        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        results = await executor.execute()
        assert results[0].error is None

    @pytest.mark.asyncio
    async def test_failed_result_has_positive_duration(self):
        """Even failed nodes should record their execution duration."""
        async def _slow_fail(node: GraphNode) -> str:
            await asyncio.sleep(0.01)
            raise RuntimeError("fail")

        nodes = [GraphNode(task_id="A")]
        executor = ParallelGraphExecutor(nodes, _slow_fail)
        results = await executor.execute()
        assert results[0].success is False
        assert results[0].duration_ms > 0


# ── Construction validation ──────────────────────────────────────────────────


class TestConstructionValidation:
    """Edge cases caught at construction time."""

    def test_unknown_dependency_raises_value_error(self):
        nodes = [GraphNode(task_id="A", depends_on=["NONEXISTENT"])]
        with pytest.raises(ValueError, match="unknown node"):
            ParallelGraphExecutor(nodes, _noop_exec)

    def test_duplicate_task_ids_last_wins_in_map(self):
        """If duplicate task_ids are provided, the node map takes the last."""
        nodes = [
            GraphNode(task_id="A", payload="first"),
            GraphNode(task_id="A", payload="second"),
        ]
        executor = ParallelGraphExecutor(nodes, _noop_exec)
        assert executor._node_map["A"].payload == "second"

    def test_multiple_unknown_deps_listed_in_error(self):
        """Error message should mention all unknown deps."""
        nodes = [GraphNode(task_id="A", depends_on=["X", "Y"])]
        with pytest.raises(ValueError, match="X"):
            ParallelGraphExecutor(nodes, _noop_exec)


# ── Wave-boundary timing (memory-read use case) ─────────────────────────────


class TestWaveBoundaryTiming:
    """Verify wave N+1 nodes run only after wave N fully completes —
    important for memory-backed handoff between dependency waves."""

    @pytest.mark.asyncio
    async def test_wave_boundary_ordering(self):
        """In A→B, B must start only after A finishes."""
        events: list[tuple[str, str]] = []

        async def _exec(node: GraphNode) -> str:
            events.append((node.task_id, "start"))
            await asyncio.sleep(0.02)
            events.append((node.task_id, "end"))
            return node.task_id

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(nodes, _exec)
        await executor.execute()

        a_end = next(i for i, e in enumerate(events) if e == ("A", "end"))
        b_start = next(i for i, e in enumerate(events) if e == ("B", "start"))
        assert a_end < b_start

    @pytest.mark.asyncio
    async def test_diamond_wave_boundary_parallel_within_wave(self):
        """Diamond A→[B,D]→C: B and D may interleave, but C starts only
        after both B and D finish."""
        events: list[tuple[str, str]] = []

        async def _exec(node: GraphNode) -> str:
            events.append((node.task_id, "start"))
            await asyncio.sleep(0.02)
            events.append((node.task_id, "end"))
            return node.task_id

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
            GraphNode(task_id="D", depends_on=["A"]),
            GraphNode(task_id="C", depends_on=["B", "D"]),
        ]
        executor = ParallelGraphExecutor(nodes, _exec)
        await executor.execute()

        b_end = next(i for i, e in enumerate(events) if e == ("B", "end"))
        d_end = next(i for i, e in enumerate(events) if e == ("D", "end"))
        c_start = next(i for i, e in enumerate(events) if e == ("C", "start"))
        # C must start after BOTH B and D end
        assert c_start > b_end
        assert c_start > d_end

    @pytest.mark.asyncio
    async def test_on_wave_start_fires_before_node_execution(self):
        """on_wave_start callback must fire before any node in that wave executes."""
        events: list[str] = []

        async def _on_wave(wave_num: int, nodes: list[GraphNode]) -> None:
            events.append(f"wave_{wave_num}_start")

        async def _exec(node: GraphNode) -> str:
            events.append(f"exec_{node.task_id}")
            return node.task_id

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(
            nodes, _exec, on_wave_start=_on_wave
        )
        await executor.execute()

        # wave_0_start must come before exec_A
        assert events.index("wave_0_start") < events.index("exec_A")
        # wave_1_start must come before exec_B
        assert events.index("wave_1_start") < events.index("exec_B")


# ── GraphNode / GraphExecutionResult dataclass tests ─────────────────────────


class TestDataclasses:
    """Verify data class fields and defaults."""

    def test_graph_node_defaults(self):
        node = GraphNode(task_id="A")
        assert node.task_id == "A"
        assert node.payload is None
        assert node.depends_on == []

    def test_graph_node_with_payload(self):
        node = GraphNode(task_id="A", payload={"key": "val"})
        assert node.payload == {"key": "val"}

    def test_graph_execution_result_defaults(self):
        r = GraphExecutionResult(task_id="A", success=True)
        assert r.result is None
        assert r.error is None
        assert r.duration_ms == 0.0

    def test_graph_execution_result_frozen(self):
        r = GraphExecutionResult(task_id="A", success=True)
        with pytest.raises(AttributeError):
            r.success = False  # type: ignore[misc]

    def test_graph_node_frozen(self):
        node = GraphNode(task_id="A")
        with pytest.raises(AttributeError):
            node.task_id = "B"  # type: ignore[misc]


# ── execute_fn with AsyncMock ─────────────────────────────────────────────────


class TestWithAsyncMock:
    """All execute_fn callbacks use mocked async functions — no live execution."""

    @pytest.mark.asyncio
    async def test_execute_fn_called_once_per_node(self):
        mock_fn = AsyncMock(return_value="ok")
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(nodes, mock_fn)
        results = await executor.execute()

        assert mock_fn.call_count == 2
        assert all(r.success for r in results)
        called_ids = [call[0][0].task_id for call in mock_fn.call_args_list]
        assert sorted(called_ids) == ["A", "B"]

    @pytest.mark.asyncio
    async def test_execute_fn_not_called_for_cancelled_nodes(self):
        """Cancelled nodes should not invoke execute_fn."""
        call_ids: list[str] = []

        async def _tracking_exec(node: GraphNode) -> str:
            call_ids.append(node.task_id)
            if node.task_id == "A":
                raise RuntimeError("A failed")
            return node.task_id

        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B", depends_on=["A"]),
        ]
        executor = ParallelGraphExecutor(nodes, _tracking_exec)
        results = await executor.execute()

        # Only A should have been called, B is cancelled before execution
        assert call_ids == ["A"]
        assert results[1].success is False

    @pytest.mark.asyncio
    async def test_mock_execute_fn_with_side_effect(self):
        """AsyncMock with side_effect to simulate per-node behavior."""
        async def _side_effect(node: GraphNode) -> str:
            if node.task_id == "B":
                raise RuntimeError("B broke")
            return f"result-{node.task_id}"

        mock_fn = AsyncMock(side_effect=_side_effect)
        nodes = [
            GraphNode(task_id="A"),
            GraphNode(task_id="B"),
        ]
        executor = ParallelGraphExecutor(nodes, mock_fn)
        results = await executor.execute()
        by_id = {r.task_id: r for r in results}

        assert by_id["A"].success is True
        assert by_id["A"].result == "result-A"
        assert by_id["B"].success is False
        assert "B broke" in (by_id["B"].error or "")
