"""Integration tests for the task-breakdown fan-out phase.

Verifies:
- Per-task agent spawning matching the task count
- Dependency-wave execution (topological ordering of depends_on edges)
- Correct ``tasks/*`` namespace keys (no collisions)
- Seed-before-dispatch ordering (seed/task_breakdown entries exist before dispatch)
- Schema-valid merged task-list artifact

All tests use mocked ``invoke_agent`` and claude-flow memory calls — no live LLM
invocations.  Covers AC-018 invariants for the task-breakdown phase.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import FanOutAgentSpec, FanOutCoordinator
from orchestrator.fanout.merge import merge_task_breakdown_artifacts, validate_merged_artifact
from orchestrator.fanout.task_breakdown import (
    _build_agent_specs,
    run_task_breakdown_fanout,
)
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


# Patch PROMPT_BUILDERS so _build_task_prompt uses the fallback prompt path
# instead of calling into the deep phases.py builder chain which requires a
# fully-wired OrchestratorConfig with inject_artifact_digests, etc.
@pytest.fixture(autouse=True)
def _patch_prompt_builders():
    """Prevent _build_task_prompt from calling into phases.py prompt builder."""
    with patch("orchestrator.phases.PROMPT_BUILDERS", {}):
        yield


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_config(
    speed_mode: SpeedMode = SpeedMode.STANDARD,
    max_concurrent: int = 5,
) -> MagicMock:
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = max_concurrent
    config.knowledge_context = None
    config.knowledge = None
    config.workspace_root = "/tmp/test"
    config.claude_flow = MagicMock()
    config.claude_flow.enabled = False
    return config


def _make_task_list(count: int, *, with_deps: bool = False) -> list[dict[str, Any]]:
    """Build a list of task dicts.

    When ``with_deps=True``, each task (except the first) depends on the
    previous task, creating a linear chain for wave testing.
    """
    tasks: list[dict[str, Any]] = []
    for i in range(1, count + 1):
        task_id = f"TASK-{i:03d}"
        deps = []
        if with_deps and i > 1:
            deps = [f"TASK-{i - 1:03d}"]
        tasks.append({
            "task_id": task_id,
            "description": f"Implement task {i} for the feature",
            "depends_on": deps,
            "acceptance_criteria": [f"AC for task {i}"],
        })
    return tasks


def _make_task_sub_artifact(task_id: str) -> dict[str, Any]:
    """Build a valid task-breakdown sub-artifact for merge testing."""
    return {
        "tasks": [
            {
                "task_id": task_id,
                "title": f"Task {task_id}",
                "description": f"Implement {task_id} for the feature request",
                "assigned_role": "backend_engineer",
                "dependencies": [],
                "acceptance_criteria": [f"AC for {task_id}"],
                "files_to_modify": [],
                "estimated_complexity": "low",
            }
        ],
        "_source_specialist": task_id,
    }


# ── Per-task agent spawning ──────────────────────────────────────────────────


class TestPerTaskAgentSpawning:
    """Verify that one agent is spawned per task."""

    def test_agent_count_matches_task_count(self) -> None:
        """3 tasks → 3 agent specs."""
        tasks = _make_task_list(3)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        assert len(specs) == 3

    def test_agent_count_matches_single_task(self) -> None:
        """1 task → 1 agent spec."""
        tasks = _make_task_list(1)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        assert len(specs) == 1

    def test_agent_count_matches_many_tasks(self) -> None:
        """10 tasks → 10 agent specs."""
        tasks = _make_task_list(10)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        assert len(specs) == 10

    def test_agent_ids_match_task_ids(self) -> None:
        """Each agent_id should equal the corresponding task_id."""
        tasks = _make_task_list(3)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        agent_ids = {s.agent_id for s in specs}
        expected = {"TASK-001", "TASK-002", "TASK-003"}
        assert agent_ids == expected


# ── Dependency-wave execution ────────────────────────────────────────────────


class TestDependencyWaveExecution:
    """Verify topological wave execution respects depends_on edges."""

    def test_linear_chain_creates_dependencies(self) -> None:
        """A linear chain (T1→T2→T3) should produce sequential depends_on."""
        tasks = _make_task_list(3, with_deps=True)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        spec_map = {s.agent_id: s for s in specs}
        assert spec_map["TASK-001"].depends_on == []
        assert spec_map["TASK-002"].depends_on == ["TASK-001"]
        assert spec_map["TASK-003"].depends_on == ["TASK-002"]

    def test_independent_tasks_have_no_deps(self) -> None:
        """Tasks without depends_on should have empty depends_on list."""
        tasks = _make_task_list(3, with_deps=False)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        for spec in specs:
            assert spec.depends_on == []

    def test_diamond_dependency(self) -> None:
        """Diamond graph: T1 → (T2, T3) → T4."""
        tasks = [
            {"task_id": "TASK-001", "description": "Root task for the feature", "depends_on": []},
            {"task_id": "TASK-002", "description": "Left branch task for feature", "depends_on": ["TASK-001"]},
            {"task_id": "TASK-003", "description": "Right branch task for feature", "depends_on": ["TASK-001"]},
            {"task_id": "TASK-004", "description": "Merge task for the feature", "depends_on": ["TASK-002", "TASK-003"]},
        ]
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        spec_map = {s.agent_id: s for s in specs}
        assert spec_map["TASK-001"].depends_on == []
        assert spec_map["TASK-002"].depends_on == ["TASK-001"]
        assert spec_map["TASK-003"].depends_on == ["TASK-001"]
        assert set(spec_map["TASK-004"].depends_on) == {"TASK-002", "TASK-003"}

    def test_external_dependencies_filtered(self) -> None:
        """Dependencies on tasks outside the current list are filtered out."""
        tasks = [
            {
                "task_id": "TASK-010",
                "description": "Task depending on external task",
                "depends_on": ["TASK-001", "TASK-999"],  # TASK-999 is external
            },
        ]
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        # TASK-999 should be filtered out, TASK-001 also filtered (not in task list)
        assert specs[0].depends_on == []

    def test_five_tasks_three_waves_ac006(self) -> None:
        """AC-006: 5 tasks with depends_on edges form exactly 3 execution waves.

        This is the primary acceptance criterion for TASK-007. The topology is:
          Wave 1: TASK-001, TASK-002  (no dependencies)
          Wave 2: TASK-003 (→ TASK-001), TASK-004 (→ TASK-002)
          Wave 3: TASK-005 (→ TASK-003, TASK-004)

        Verifies that:
          - Exactly 5 agents are spawned (one per task)
          - depends_on edges are correctly mapped to FanOutAgentSpec.depends_on
          - ParallelGraphExecutor produces exactly 3 sequential waves
        """
        from orchestrator.parallel_graph import GraphNode, ParallelGraphExecutor

        tasks = [
            {
                "task_id": "TASK-001",
                "description": "Foundation task for the feature, no dependencies",
                "depends_on": [],
            },
            {
                "task_id": "TASK-002",
                "description": "Parallel foundation task for the feature",
                "depends_on": [],
            },
            {
                "task_id": "TASK-003",
                "description": "Build on TASK-001 for the feature",
                "depends_on": ["TASK-001"],
            },
            {
                "task_id": "TASK-004",
                "description": "Build on TASK-002 for the feature",
                "depends_on": ["TASK-002"],
            },
            {
                "task_id": "TASK-005",
                "description": "Final integration task depending on TASK-003 and TASK-004",
                "depends_on": ["TASK-003", "TASK-004"],
            },
        ]
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="Build feature with 5 tasks in 3 waves",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )

        # Verify exactly 5 agents are spawned (one per task)
        assert len(specs) == 5, f"Expected 5 agents, got {len(specs)}"

        spec_map = {s.agent_id: s for s in specs}

        # Verify depends_on edges are correctly mapped
        assert spec_map["TASK-001"].depends_on == []
        assert spec_map["TASK-002"].depends_on == []
        assert spec_map["TASK-003"].depends_on == ["TASK-001"]
        assert spec_map["TASK-004"].depends_on == ["TASK-002"]
        assert set(spec_map["TASK-005"].depends_on) == {"TASK-003", "TASK-004"}

        # Verify the ParallelGraphExecutor topological sort produces 3 waves
        nodes = [
            GraphNode(
                task_id=s.agent_id,
                payload=s,
                depends_on=list(s.depends_on),
            )
            for s in specs
        ]
        from unittest.mock import AsyncMock
        executor = ParallelGraphExecutor(nodes=nodes, execute_fn=AsyncMock())
        waves = executor.topological_sort()

        assert len(waves) == 3, f"Expected 3 waves, got {len(waves)}"

        wave1_ids = {n.task_id for n in waves[0]}
        assert wave1_ids == {"TASK-001", "TASK-002"}, (
            f"Wave 1 should contain TASK-001 and TASK-002, got {wave1_ids}"
        )

        wave2_ids = {n.task_id for n in waves[1]}
        assert wave2_ids == {"TASK-003", "TASK-004"}, (
            f"Wave 2 should contain TASK-003 and TASK-004, got {wave2_ids}"
        )

        wave3_ids = {n.task_id for n in waves[2]}
        assert wave3_ids == {"TASK-005"}, (
            f"Wave 3 should contain only TASK-005, got {wave3_ids}"
        )

        # Verify total agents across all waves equals 5
        assert sum(len(w) for w in waves) == 5


# ── Namespace key tests ──────────────────────────────────────────────────────


class TestTaskBreakdownNamespaceKeys:
    """Verify tasks/* namespace keys and uniqueness."""

    def test_namespace_keys_use_tasks_prefix(self) -> None:
        """All task-agent namespace keys must start with 'tasks/'."""
        tasks = _make_task_list(4)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        for spec in specs:
            assert spec.namespace_key.startswith("tasks/"), (
                f"Expected 'tasks/' prefix, got '{spec.namespace_key}'"
            )

    def test_no_namespace_key_collisions(self) -> None:
        """All task agents must have unique namespace keys."""
        tasks = _make_task_list(5)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        keys = [s.namespace_key for s in specs]
        assert len(keys) == len(set(keys)), f"Duplicate keys: {keys}"

    def test_namespace_key_includes_task_id(self) -> None:
        """Namespace key should be tasks/<task_id>."""
        tasks = _make_task_list(2)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        assert specs[0].namespace_key == "tasks/TASK-001"
        assert specs[1].namespace_key == "tasks/TASK-002"

    def test_duplicate_task_ids_raise(self) -> None:
        """Duplicate task IDs in the task list should raise ValueError."""
        tasks = [
            {"task_id": "TASK-001", "description": "First task for feature"},
            {"task_id": "TASK-001", "description": "Duplicate task for feature"},
        ]
        config = _make_config()
        with pytest.raises(ValueError, match="Duplicate task_id"):
            _build_agent_specs(
                task_list=tasks,
                feature_request="feature",
                workspace=Path("/tmp"),
                config=config,
                model=ModelTier.SONNET,
            )


# ── Seed-before-dispatch ordering ────────────────────────────────────────────


class TestTaskBreakdownSeedBeforeDispatch:
    """Verify seed/task_breakdown entries are written before agent dispatch."""

    @pytest.mark.asyncio
    async def test_seed_memory_called_before_dispatch(self) -> None:
        """seed_memory must be called before dispatch."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)
        call_order: list[str] = []

        with patch(
            "orchestrator.fanout.task_breakdown.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord

            async def _track_seed(*a: Any, **kw: Any) -> None:
                call_order.append("seed_memory")

            async def _track_dispatch(*a: Any, **kw: Any) -> None:
                call_order.append("dispatch")
                return None

            mock_coord.seed_memory.side_effect = _track_seed
            mock_coord.dispatch.side_effect = _track_dispatch

            await run_task_breakdown_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build feature",
                task_list=_make_task_list(3),
            )

            assert call_order == ["seed_memory", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_contains_feature_request_and_task_list(self) -> None:
        """Seed must include feature_request and task_list."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.task_breakdown.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_task_breakdown_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="Build dashboard",
                task_list=_make_task_list(2),
            )

            mock_coord.seed_memory.assert_awaited_once()
            seed_call = mock_coord.seed_memory.call_args
            upstream = seed_call.args[0] if seed_call.args else seed_call.kwargs.get("upstream_data", {})
            assert "feature_request" in upstream
            assert "task_list" in upstream

    @pytest.mark.asyncio
    async def test_seed_prefix_is_seed_task_breakdown(self) -> None:
        """The namespace manager generates seed/task_breakdown prefix."""
        from orchestrator.fanout.memory_namespace import MemoryNamespaceManager

        mgr = MemoryNamespaceManager(phase="task_breakdown")
        assert mgr.seed_prefix() == "seed/task_breakdown"


# ── Schema-valid merged artifact ─────────────────────────────────────────────


class TestMergedTaskListValidation:
    """Verify merged task-list artifact passes Pydantic validation."""

    def test_merged_artifact_validates(self) -> None:
        """Merging valid sub-artifacts should produce a schema-valid tasks dict."""
        sub_artifacts = [
            _make_task_sub_artifact("TASK-001"),
            _make_task_sub_artifact("TASK-002"),
            _make_task_sub_artifact("TASK-003"),
        ]

        merged = merge_task_breakdown_artifacts(sub_artifacts)
        validate_merged_artifact(merged, "tasks")

        assert len(merged["tasks"]) == 3
        assert "merge_metadata" in merged

    def test_merged_artifact_rejects_duplicate_task_ids(self) -> None:
        """Merging sub-artifacts with duplicate task_ids should raise ValueError."""
        sub_artifacts = [
            _make_task_sub_artifact("TASK-001"),
            _make_task_sub_artifact("TASK-001"),  # duplicate
        ]
        with pytest.raises(ValueError, match="Duplicate task_id"):
            merge_task_breakdown_artifacts(sub_artifacts)

    def test_merged_artifact_preserves_all_tasks(self) -> None:
        """All tasks from all sub-artifacts should be present in the merged result."""
        sub_artifacts = [
            _make_task_sub_artifact(f"TASK-{i:03d}") for i in range(1, 6)
        ]
        merged = merge_task_breakdown_artifacts(sub_artifacts)
        merged_ids = {t["task_id"] for t in merged["tasks"]}
        expected = {f"TASK-{i:03d}" for i in range(1, 6)}
        assert merged_ids == expected

    def test_merge_validates_depends_on_key_refs(self) -> None:
        """merge_task_breakdown_artifacts validates both 'dependencies' and 'depends_on' keys."""
        # Sub-artifact where agent used 'depends_on' instead of 'dependencies'
        sub_artifacts = [
            _make_task_sub_artifact("TASK-001"),
            {
                "tasks": [
                    {
                        "task_id": "TASK-002",
                        "title": "Task TASK-002",
                        "description": "Implement TASK-002 for the feature request",
                        "assigned_role": "backend_engineer",
                        "depends_on": ["TASK-NONEXISTENT"],  # invalid ref via depends_on key
                        "dependencies": [],
                        "acceptance_criteria": ["AC for TASK-002"],
                        "files_to_modify": [],
                        "estimated_complexity": "low",
                    }
                ],
                "_source_specialist": "TASK-002",
            },
        ]
        with pytest.raises(ValueError, match="TASK-NONEXISTENT"):
            merge_task_breakdown_artifacts(sub_artifacts)


# ── End-to-end fan-out ───────────────────────────────────────────────────────


class TestEndToEndTaskBreakdown:
    """End-to-end task-breakdown fan-out with mocked agent invocation."""

    @pytest.mark.asyncio
    async def test_turbo_mode_returns_none(self) -> None:
        """Turbo mode skips fan-out entirely."""
        config = _make_config(speed_mode=SpeedMode.TURBO)

        result = await run_task_breakdown_fanout(
            config=config,
            workspace=Path("/tmp/test"),
            feature_request="feature",
            task_list=_make_task_list(3),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_task_list_raises(self) -> None:
        """Empty task list should raise ValueError."""
        config = _make_config()
        with pytest.raises(ValueError, match="task_list is empty"):
            await run_task_breakdown_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                task_list=[],
            )

    @pytest.mark.asyncio
    async def test_dispatches_correct_agent_count(self) -> None:
        """4 tasks → 4 agents dispatched."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.task_breakdown.FanOutCoordinator"
        ) as MockCoordinator:
            mock_coord = AsyncMock()
            MockCoordinator.return_value = mock_coord
            mock_coord.dispatch.return_value = None

            await run_task_breakdown_fanout(
                config=config,
                workspace=Path("/tmp/test"),
                feature_request="feature",
                task_list=_make_task_list(4),
            )

            dispatch_call = mock_coord.dispatch.call_args
            agents = dispatch_call.kwargs.get(
                "agents", dispatch_call.args[0] if dispatch_call.args else []
            )
            assert len(agents) == 4

    @pytest.mark.asyncio
    async def test_all_agents_use_per_task_agent_role(self) -> None:
        """Every task agent should use the PER_TASK_AGENT role."""
        tasks = _make_task_list(3)
        config = _make_config()
        specs = _build_agent_specs(
            task_list=tasks,
            feature_request="feature",
            workspace=Path("/tmp"),
            config=config,
            model=ModelTier.SONNET,
        )
        for spec in specs:
            assert spec.role == AgentRole.PER_TASK_AGENT.value
