"""Unit tests for TaskBreakdownFanOut — task-breakdown-phase coordinator."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
    FanOutDispatchResult,
)
from orchestrator.fanout.task_breakdown import (
    _NAMESPACE_PREFIX,
    _build_agent_specs,
    _build_task_prompt,
    _extract_sub_artifact,
    _merge_fn,
    run_task_breakdown_fanout,
)
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


# ── Fixtures ──────────────────────────────────────────────────────────────────


def _make_config(
    speed_mode: SpeedMode | None = None,
    max_concurrent: int = 5,
) -> MagicMock:
    """Build a minimal OrchestratorConfig mock."""
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = max_concurrent
    config.knowledge_context = None
    config.claude_flow.enabled = False
    config.knowledge.inject_artifact_digests = False
    config.workspace_root = "/tmp/test-project"
    return config


def _make_task(
    task_id: str,
    description: str = "Do something",
    depends_on: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
) -> dict[str, Any]:
    """Create a minimal task dict."""
    task: dict[str, Any] = {
        "task_id": task_id,
        "description": description,
    }
    if depends_on is not None:
        task["depends_on"] = depends_on
    if acceptance_criteria is not None:
        task["acceptance_criteria"] = acceptance_criteria
    return task


WORKSPACE = Path("/tmp/test-workspace")
FEATURE_REQUEST = "Build a dashboard feature"


# ── _build_agent_specs tests ──────────────────────────────────────────────────


class TestBuildAgentSpecs:
    """Tests for _build_agent_specs."""

    def test_single_task_no_deps(self):
        tasks = [_make_task("T1")]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        assert len(specs) == 1
        assert specs[0].agent_id == "T1"
        assert specs[0].namespace_key == "tasks/T1"
        assert specs[0].role == AgentRole.PER_TASK_AGENT.value
        assert specs[0].depends_on == []
        assert specs[0].model == ModelTier.SONNET

    def test_multiple_tasks_with_deps(self):
        tasks = [
            _make_task("T1"),
            _make_task("T2", depends_on=["T1"]),
            _make_task("T3", depends_on=["T1", "T2"]),
        ]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        assert len(specs) == 3
        assert specs[0].depends_on == []
        assert specs[1].depends_on == ["T1"]
        assert specs[2].depends_on == ["T1", "T2"]

    def test_namespace_keys_unique(self):
        tasks = [_make_task(f"TASK-{i:03d}") for i in range(10)]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        keys = [s.namespace_key for s in specs]
        assert len(keys) == len(set(keys)), "Namespace keys must be unique"

    def test_namespace_key_pattern(self):
        tasks = [_make_task("TASK-001"), _make_task("TASK-002")]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        for spec in specs:
            assert spec.namespace_key.startswith("tasks/")
            assert spec.agent_id in spec.namespace_key

    def test_duplicate_task_ids_raises(self):
        tasks = [_make_task("T1"), _make_task("T1")]
        config = _make_config()
        with pytest.raises(ValueError, match="Duplicate task_id"):
            _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

    def test_missing_task_id_raises(self):
        tasks = [{"description": "no task_id"}]
        config = _make_config()
        with pytest.raises(ValueError, match="missing a 'task_id'"):
            _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

    def test_external_deps_filtered(self):
        """Dependencies referencing task IDs outside the list are filtered out."""
        tasks = [_make_task("T1", depends_on=["EXTERNAL-1", "EXTERNAL-2"])]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        assert specs[0].depends_on == [], (
            "External dependencies should be filtered out"
        )

    def test_dependencies_key_alias(self):
        """Tasks using 'dependencies' instead of 'depends_on' are handled."""
        tasks = [
            _make_task("T1"),
            {"task_id": "T2", "description": "test", "dependencies": ["T1"]},
        ]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        assert specs[1].depends_on == ["T1"]

    def test_model_tier_propagated(self):
        tasks = [_make_task("T1")]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.OPUS)

        assert specs[0].model == ModelTier.OPUS

    def test_role_is_per_task_agent(self):
        tasks = [_make_task("T1"), _make_task("T2")]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        for spec in specs:
            assert spec.role == "per_task_agent"

    def test_string_depends_on_handled(self):
        """A single string depends_on is converted to a list."""
        tasks = [
            _make_task("T1"),
            {"task_id": "T2", "description": "test", "depends_on": "T1"},
        ]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        assert specs[1].depends_on == ["T1"]


# ── _build_task_prompt tests ──────────────────────────────────────────────────


class TestBuildTaskPrompt:
    """Tests for _build_task_prompt."""

    def test_fallback_prompt_includes_task_id(self):
        task = _make_task("T-001", description="Implement login")
        config = _make_config()

        with patch.dict("sys.modules", {"orchestrator.phases": None}):
            prompt = _build_task_prompt(task, FEATURE_REQUEST, WORKSPACE, config)

        assert "T-001" in prompt

    def test_fallback_prompt_includes_description(self):
        task = _make_task("T-001", description="Implement login")
        config = _make_config()

        with patch.dict("sys.modules", {"orchestrator.phases": None}):
            prompt = _build_task_prompt(task, FEATURE_REQUEST, WORKSPACE, config)

        assert "Implement login" in prompt

    def test_fallback_prompt_includes_acceptance_criteria(self):
        task = _make_task(
            "T-001",
            acceptance_criteria=["Users can log in", "Session is created"],
        )
        config = _make_config()

        with patch.dict("sys.modules", {"orchestrator.phases": None}):
            prompt = _build_task_prompt(task, FEATURE_REQUEST, WORKSPACE, config)

        assert "Users can log in" in prompt
        assert "Session is created" in prompt

    def test_fallback_prompt_includes_feature_request(self):
        task = _make_task("T-001")
        config = _make_config()

        with patch.dict("sys.modules", {"orchestrator.phases": None}):
            prompt = _build_task_prompt(task, FEATURE_REQUEST, WORKSPACE, config)

        assert FEATURE_REQUEST in prompt


# ── _extract_sub_artifact tests ───────────────────────────────────────────────


class TestExtractSubArtifact:
    """Tests for _extract_sub_artifact."""

    def test_none_input(self):
        assert _extract_sub_artifact("T1", None) is None

    def test_dict_with_tasks_key(self):
        result = _extract_sub_artifact(
            "T1", {"tasks": [{"task_id": "T1"}]}
        )
        assert result is not None
        assert result["tasks"] == [{"task_id": "T1"}]
        assert result["_source_specialist"] == "T1"

    def test_dict_without_tasks_key(self):
        result = _extract_sub_artifact("T1", {"task_id": "T1", "status": "done"})
        assert result is not None
        assert result["tasks"] == [{"task_id": "T1", "status": "done"}]

    def test_object_with_output_attr(self):
        mock_result = MagicMock()
        mock_result.output = {"tasks": [{"task_id": "T1"}]}
        mock_result.result = None

        result = _extract_sub_artifact("T1", mock_result)
        assert result is not None
        assert "tasks" in result

    def test_object_with_json_string_output(self):
        mock_result = MagicMock()
        mock_result.output = json.dumps({"tasks": [{"task_id": "T1"}]})
        mock_result.result = None

        result = _extract_sub_artifact("T1", mock_result)
        assert result is not None
        assert result["tasks"] == [{"task_id": "T1"}]

    def test_object_with_invalid_json_returns_none(self):
        mock_result = MagicMock()
        mock_result.output = "not valid json{{"
        mock_result.result = None

        result = _extract_sub_artifact("T1", mock_result)
        assert result is None

    def test_empty_dict_wraps_to_empty_tasks(self):
        result = _extract_sub_artifact("T1", {})
        assert result is not None
        assert result["tasks"] == []


# ── _merge_fn tests ───────────────────────────────────────────────────────────


def _make_valid_task_dict(task_id: str) -> dict[str, Any]:
    """Create a schema-compliant task dict for test purposes."""
    return {
        "task_id": task_id,
        "title": f"Implement {task_id}",
        "description": f"Implement the feature for {task_id} as specified in requirements",
        "assigned_role": "backend_engineer",
        "acceptance_criteria": [f"Feature {task_id} is implemented correctly"],
        "estimated_complexity": "medium",
        "dependencies": [],
    }


class TestMergeFn:
    """Tests for the _merge_fn passed to FanOutCoordinator.dispatch."""

    @pytest.mark.asyncio
    async def test_merge_successful_results(self):
        results = [
            GraphExecutionResult(
                task_id="TASK-001",
                success=True,
                result={"tasks": [_make_valid_task_dict("TASK-001")]},
            ),
            GraphExecutionResult(
                task_id="TASK-002",
                success=True,
                result={"tasks": [_make_valid_task_dict("TASK-002")]},
            ),
        ]

        merged = await _merge_fn(results)
        assert "tasks" in merged
        task_ids = [t["task_id"] for t in merged["tasks"]]
        assert "TASK-001" in task_ids
        assert "TASK-002" in task_ids

    @pytest.mark.asyncio
    async def test_merge_skips_failed_results(self):
        results = [
            GraphExecutionResult(
                task_id="TASK-001",
                success=True,
                result={"tasks": [_make_valid_task_dict("TASK-001")]},
            ),
            GraphExecutionResult(
                task_id="TASK-002",
                success=False,
                error="Agent crashed",
            ),
        ]

        merged = await _merge_fn(results)
        task_ids = [t["task_id"] for t in merged["tasks"]]
        assert "TASK-001" in task_ids
        assert "TASK-002" not in task_ids

    @pytest.mark.asyncio
    async def test_merge_all_failed_returns_empty(self):
        results = [
            GraphExecutionResult(task_id="TASK-001", success=False, error="fail"),
            GraphExecutionResult(task_id="TASK-002", success=False, error="fail"),
        ]

        merged = await _merge_fn(results)
        assert merged == {"tasks": []}

    @pytest.mark.asyncio
    async def test_merge_preserves_task_metadata(self):
        task = _make_valid_task_dict("TASK-001")
        task["description"] = "Implement the primary dashboard feature for the application"
        task["acceptance_criteria"] = ["Dashboard renders correctly"]
        results = [
            GraphExecutionResult(
                task_id="TASK-001",
                success=True,
                result={"tasks": [task]},
            ),
        ]

        merged = await _merge_fn(results)
        result_task = merged["tasks"][0]
        assert result_task["description"] == "Implement the primary dashboard feature for the application"
        assert result_task["dependencies"] == []
        assert result_task["acceptance_criteria"] == ["Dashboard renders correctly"]

    @pytest.mark.asyncio
    async def test_merge_deduplicates_task_ids(self):
        """_merge_fn should propagate the ValueError for duplicate task_ids from merge."""
        import pytest
        from orchestrator.fanout.merge import merge_task_breakdown_artifacts

        # Two sub-artifacts with the same task_id simulate agent duplication error
        sub_artifacts = [
            {"tasks": [_make_valid_task_dict("TASK-001")], "_source_specialist": "a1"},
            {"tasks": [_make_valid_task_dict("TASK-001")], "_source_specialist": "a2"},  # dup
        ]
        with pytest.raises(ValueError, match="Duplicate task_id"):
            merge_task_breakdown_artifacts(sub_artifacts)


# ── run_task_breakdown_fanout tests ───────────────────────────────────────────


class TestRunTaskBreakdownFanout:
    """Tests for the top-level run_task_breakdown_fanout function."""

    @pytest.mark.asyncio
    async def test_empty_task_list_raises(self):
        config = _make_config()
        with pytest.raises(ValueError, match="task_list is empty"):
            await run_task_breakdown_fanout(
                config=config,
                workspace=WORKSPACE,
                feature_request=FEATURE_REQUEST,
                task_list=[],
            )

    @pytest.mark.asyncio
    async def test_turbo_mode_returns_none(self):
        config = _make_config(speed_mode=SpeedMode.TURBO)
        tasks = [_make_task("T1")]

        result = await run_task_breakdown_fanout(
            config=config,
            workspace=WORKSPACE,
            feature_request=FEATURE_REQUEST,
            task_list=tasks,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_dispatches_correct_agent_count(self):
        config = _make_config()
        tasks = [
            _make_task("T1"),
            _make_task("T2", depends_on=["T1"]),
            _make_task("T3"),
        ]

        dispatched_agents: list[FanOutAgentSpec] = []

        async def mock_dispatch(agents, merge_fn):
            dispatched_agents.extend(agents)
            mock_results = [
                GraphExecutionResult(
                    task_id=a.agent_id,
                    success=True,
                    result={"tasks": [_make_valid_task_dict(f"TASK-{i:03d}")]},
                )
                for i, a in enumerate(agents, 1)
            ]
            merged = await merge_fn(mock_results)
            return FanOutDispatchResult(
                artifact=merged,
                telemetry=FanOutTelemetry(
                    agent_count=len(agents),
                    per_agent_duration_ms={},
                    wave_count=1,
                    total_phase_duration_ms=100.0,
                    merge_duration_ms=10.0,
                ),
                results=mock_results,
            )

        with patch.object(
            FanOutCoordinator, "dispatch", side_effect=mock_dispatch
        ), patch.object(
            FanOutCoordinator, "seed_memory", new_callable=AsyncMock
        ):
            result = await run_task_breakdown_fanout(
                config=config,
                workspace=WORKSPACE,
                feature_request=FEATURE_REQUEST,
                task_list=tasks,
            )

        assert len(dispatched_agents) == 3
        assert result is not None
        assert result.artifact is not None

    @pytest.mark.asyncio
    async def test_dependency_graph_preserved(self):
        config = _make_config()
        tasks = [
            _make_task("T1"),
            _make_task("T2", depends_on=["T1"]),
            _make_task("T3", depends_on=["T1", "T2"]),
        ]

        dispatched_agents: list[FanOutAgentSpec] = []

        async def mock_dispatch(agents, merge_fn):
            dispatched_agents.extend(agents)
            return FanOutDispatchResult(
                artifact={"tasks": []},
                telemetry=FanOutTelemetry(
                    agent_count=len(agents),
                    per_agent_duration_ms={},
                    wave_count=2,
                    total_phase_duration_ms=100.0,
                    merge_duration_ms=10.0,
                ),
                results=[],
            )

        with patch.object(
            FanOutCoordinator, "dispatch", side_effect=mock_dispatch
        ), patch.object(
            FanOutCoordinator, "seed_memory", new_callable=AsyncMock
        ):
            await run_task_breakdown_fanout(
                config=config,
                workspace=WORKSPACE,
                feature_request=FEATURE_REQUEST,
                task_list=tasks,
            )

        agent_map = {a.agent_id: a for a in dispatched_agents}
        assert agent_map["T1"].depends_on == []
        assert agent_map["T2"].depends_on == ["T1"]
        assert agent_map["T3"].depends_on == ["T1", "T2"]

    @pytest.mark.asyncio
    async def test_seeds_memory_before_dispatch(self):
        config = _make_config()
        tasks = [_make_task("T1")]

        call_order: list[str] = []

        async def mock_seed_memory(upstream_data, prefix=None):
            call_order.append("seed")

        async def mock_dispatch(agents, merge_fn):
            call_order.append("dispatch")
            return FanOutDispatchResult(
                artifact={"tasks": []},
                telemetry=FanOutTelemetry(
                    agent_count=1,
                    per_agent_duration_ms={},
                    wave_count=1,
                    total_phase_duration_ms=100.0,
                    merge_duration_ms=10.0,
                ),
                results=[],
            )

        with patch.object(
            FanOutCoordinator, "seed_memory", side_effect=mock_seed_memory
        ), patch.object(
            FanOutCoordinator, "dispatch", side_effect=mock_dispatch
        ):
            await run_task_breakdown_fanout(
                config=config,
                workspace=WORKSPACE,
                feature_request=FEATURE_REQUEST,
                task_list=tasks,
            )

        assert call_order == ["seed", "dispatch"]

    @pytest.mark.asyncio
    async def test_seed_memory_includes_task_list(self):
        config = _make_config()
        tasks = [_make_task("T1"), _make_task("T2")]
        seeded_data: dict[str, Any] = {}

        async def mock_seed_memory(upstream_data, prefix=None):
            seeded_data.update(upstream_data)

        async def mock_dispatch(agents, merge_fn):
            return FanOutDispatchResult(
                artifact={"tasks": []},
                telemetry=FanOutTelemetry(
                    agent_count=2,
                    per_agent_duration_ms={},
                    wave_count=1,
                    total_phase_duration_ms=100.0,
                    merge_duration_ms=10.0,
                ),
                results=[],
            )

        with patch.object(
            FanOutCoordinator, "seed_memory", side_effect=mock_seed_memory
        ), patch.object(
            FanOutCoordinator, "dispatch", side_effect=mock_dispatch
        ):
            await run_task_breakdown_fanout(
                config=config,
                workspace=WORKSPACE,
                feature_request=FEATURE_REQUEST,
                task_list=tasks,
            )

        assert "feature_request" in seeded_data
        assert "task_list" in seeded_data
        assert seeded_data["feature_request"] == FEATURE_REQUEST

    @pytest.mark.asyncio
    async def test_custom_model_tier(self):
        config = _make_config()
        tasks = [_make_task("T1")]
        dispatched_agents: list[FanOutAgentSpec] = []

        async def mock_dispatch(agents, merge_fn):
            dispatched_agents.extend(agents)
            return FanOutDispatchResult(
                artifact={"tasks": []},
                telemetry=FanOutTelemetry(
                    agent_count=1,
                    per_agent_duration_ms={},
                    wave_count=1,
                    total_phase_duration_ms=100.0,
                    merge_duration_ms=10.0,
                ),
                results=[],
            )

        with patch.object(
            FanOutCoordinator, "dispatch", side_effect=mock_dispatch
        ), patch.object(
            FanOutCoordinator, "seed_memory", new_callable=AsyncMock
        ):
            await run_task_breakdown_fanout(
                config=config,
                workspace=WORKSPACE,
                feature_request=FEATURE_REQUEST,
                task_list=tasks,
                model=ModelTier.OPUS,
            )

        assert dispatched_agents[0].model == ModelTier.OPUS


# ── Topological wave correctness ──────────────────────────────────────────────


class TestTopologicalWaves:
    """Verify that the dependency graph produces correct execution waves."""

    def test_linear_chain_produces_sequential_waves(self):
        """T1 → T2 → T3 should produce 3 waves."""
        tasks = [
            _make_task("T1"),
            _make_task("T2", depends_on=["T1"]),
            _make_task("T3", depends_on=["T2"]),
        ]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        # Import and use the parallel graph to verify wave structure
        from orchestrator.parallel_graph import GraphNode, ParallelGraphExecutor

        nodes = [
            GraphNode(task_id=s.agent_id, payload=s, depends_on=list(s.depends_on))
            for s in specs
        ]
        executor = ParallelGraphExecutor(
            nodes=nodes,
            execute_fn=AsyncMock(),
        )
        waves = executor.topological_sort()

        assert len(waves) == 3
        assert waves[0][0].task_id == "T1"
        assert waves[1][0].task_id == "T2"
        assert waves[2][0].task_id == "T3"

    def test_independent_tasks_in_single_wave(self):
        """All independent tasks should be in wave 1."""
        tasks = [_make_task(f"T{i}") for i in range(5)]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        from orchestrator.parallel_graph import GraphNode, ParallelGraphExecutor

        nodes = [
            GraphNode(task_id=s.agent_id, payload=s, depends_on=list(s.depends_on))
            for s in specs
        ]
        executor = ParallelGraphExecutor(
            nodes=nodes,
            execute_fn=AsyncMock(),
        )
        waves = executor.topological_sort()

        assert len(waves) == 1
        assert len(waves[0]) == 5

    def test_diamond_dependency(self):
        """Diamond: T1 → T2, T1 → T3, T2+T3 → T4."""
        tasks = [
            _make_task("T1"),
            _make_task("T2", depends_on=["T1"]),
            _make_task("T3", depends_on=["T1"]),
            _make_task("T4", depends_on=["T2", "T3"]),
        ]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        from orchestrator.parallel_graph import GraphNode, ParallelGraphExecutor

        nodes = [
            GraphNode(task_id=s.agent_id, payload=s, depends_on=list(s.depends_on))
            for s in specs
        ]
        executor = ParallelGraphExecutor(
            nodes=nodes,
            execute_fn=AsyncMock(),
        )
        waves = executor.topological_sort()

        assert len(waves) == 3
        wave_ids = [[n.task_id for n in w] for w in waves]
        assert wave_ids[0] == ["T1"]
        assert set(wave_ids[1]) == {"T2", "T3"}
        assert wave_ids[2] == ["T4"]

    def test_five_tasks_three_waves_ac006(self):
        """AC-006: 5 tasks with depends_on forming 3 waves spawn exactly 5 agents in 3 waves.

        Topology:
          Wave 1: TASK-001, TASK-002 (no deps)
          Wave 2: TASK-003 (→ TASK-001), TASK-004 (→ TASK-002)
          Wave 3: TASK-005 (→ TASK-003, TASK-004)
        """
        tasks = [
            _make_task("TASK-001"),
            _make_task("TASK-002"),
            _make_task("TASK-003", depends_on=["TASK-001"]),
            _make_task("TASK-004", depends_on=["TASK-002"]),
            _make_task("TASK-005", depends_on=["TASK-003", "TASK-004"]),
        ]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        # Verify exactly 5 agents are spawned (one per task)
        assert len(specs) == 5, f"Expected 5 agents, got {len(specs)}"

        from orchestrator.parallel_graph import GraphNode, ParallelGraphExecutor

        nodes = [
            GraphNode(task_id=s.agent_id, payload=s, depends_on=list(s.depends_on))
            for s in specs
        ]
        executor = ParallelGraphExecutor(
            nodes=nodes,
            execute_fn=AsyncMock(),
        )
        waves = executor.topological_sort()

        # Verify exactly 3 sequential waves
        assert len(waves) == 3, f"Expected 3 waves, got {len(waves)}"

        # Wave 1: both independent tasks
        wave1_ids = {n.task_id for n in waves[0]}
        assert wave1_ids == {"TASK-001", "TASK-002"}, f"Wave 1 should be {{TASK-001, TASK-002}}, got {wave1_ids}"

        # Wave 2: tasks depending on wave-1 tasks
        wave2_ids = {n.task_id for n in waves[1]}
        assert wave2_ids == {"TASK-003", "TASK-004"}, f"Wave 2 should be {{TASK-003, TASK-004}}, got {wave2_ids}"

        # Wave 3: final task depending on both wave-2 tasks
        wave3_ids = {n.task_id for n in waves[2]}
        assert wave3_ids == {"TASK-005"}, f"Wave 3 should be {{TASK-005}}, got {wave3_ids}"

        # Verify total agent count across all waves equals 5
        total_agents_across_waves = sum(len(w) for w in waves)
        assert total_agents_across_waves == 5, (
            f"Expected 5 total agents across waves, got {total_agents_across_waves}"
        )


# ── Namespace key collision tests ─────────────────────────────────────────────


class TestNamespaceKeys:
    """Verify namespace key correctness and uniqueness."""

    def test_keys_follow_pattern(self):
        tasks = [_make_task("TASK-001"), _make_task("TASK-002"), _make_task("TASK-003")]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        for spec in specs:
            assert spec.namespace_key == f"tasks/{spec.agent_id}"

    def test_no_collisions_across_many_tasks(self):
        tasks = [_make_task(f"T-{i:04d}") for i in range(100)]
        config = _make_config()
        specs = _build_agent_specs(tasks, FEATURE_REQUEST, WORKSPACE, config, ModelTier.SONNET)

        keys = [s.namespace_key for s in specs]
        assert len(keys) == len(set(keys))
