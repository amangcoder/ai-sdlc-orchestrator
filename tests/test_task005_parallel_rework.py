"""Tests for TASK-005: parallel fixer dispatch in _handle_verdict_rework.

Covers:
- REQ-012: parallel dispatch path activated when 2+ independent clusters detected
- REQ-005: single cluster or parallel_fixers=False falls back to single-agent path
- REQ-013: fix-cycle counter incremented by exactly 1 regardless of agent count
- AC-001: auth.py + payments.py clusters → exactly 2 parallel invocations
- AC-003: parallel_fixers=False with 4 independent issues → exactly 1 invocation
- AC-008: ParallelFixerRoundRecord telemetry recorded correctly
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fixer import IssueCluster
from orchestrator.fixer.parallel_dispatcher import ParallelFixerResult
from orchestrator.models import (
    AgentRole,
    FixerConfig,
    OrchestratorConfig,
    ParallelFixerRoundRecord,
    PhaseState,
    PhaseStatus,
    RunState,
    WorkflowStepDefinition,
    WorkflowType,
)
from orchestrator.workflow_engine import WorkflowEngine
from orchestrator.workflows import WorkflowDefinition


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "artifacts").mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture
def run_state(workspace: Path) -> RunState:
    return RunState(
        run_id="test-parallel-rework-001",
        feature_request="Build a payment processing system",
        workspace_dir=str(workspace),
    )


@pytest.fixture
def review_workflow() -> WorkflowDefinition:
    return WorkflowDefinition(
        name="Test Parallel Fixer Workflow",
        workflow_type=WorkflowType.FEATURE_DEVELOPMENT,
        steps=[
            WorkflowStepDefinition(
                name="Implementation",
                agent_role=AgentRole.BACKEND_ENGINEER,
                inputs=[],
                outputs=[],
                next="Code Review",
                parallel=True,
            ),
            WorkflowStepDefinition(
                name="Code Review",
                agent_role=AgentRole.BACKEND_CODE_REVIEWER,
                inputs=[],
                outputs=["review"],
                next=None,
                on_fail="Implementation",
            ),
        ],
    )


@pytest.fixture
def review_step(review_workflow) -> WorkflowStepDefinition:
    return next(s for s in review_workflow.steps if s.name == "Code Review")


def _make_engine(
    review_workflow, run_state, workspace, parallel_fixers: bool = True
) -> WorkflowEngine:
    config = OrchestratorConfig(
        fixer=FixerConfig(enabled=True, parallel_fixers=parallel_fixers),
    )
    return WorkflowEngine(
        workflow=review_workflow,
        state=run_state,
        config=config,
        project_root=workspace,
    )


def _write_review_artifact(workspace: Path, issues: list[dict]) -> None:
    """Write a rejected review artifact with the given issues."""
    data = {
        "verdict": "reject",
        "summary": "Multiple issues found.",
        "issues": issues,
    }
    artifact_path = workspace / "artifacts" / "review.json"
    artifact_path.write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# Tests: REQ-012 — parallel dispatch with 2+ independent clusters
# ---------------------------------------------------------------------------


class TestParallelDispatchActivation:
    """REQ-012: _handle_verdict_rework uses parallel dispatch when 2+ clusters."""

    @pytest.mark.asyncio
    async def test_two_clusters_triggers_parallel_dispatch(
        self, review_workflow, run_state, workspace, review_step
    ):
        """AC-001: auth.py + payments.py clusters → exactly 2 parallel agents."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=True)

        # Write review artifact with issues in separate files
        _write_review_artifact(workspace, [
            {"severity": "critical", "file_path": "auth.py", "description": "SQL injection in login"},
            {"severity": "major", "file_path": "payments.py", "description": "Missing validation"},
        ])

        dispatch_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=0.50,
            merge_warnings=[],
        )

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=dispatch_result,
        ) as mock_dispatch, patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            # Return 2 independent clusters
            mock_cluster.return_value = [
                IssueCluster(
                    cluster_id="0",
                    issues=[MagicMock(file_path="auth.py")],
                    files=frozenset(["auth.py"]),
                ),
                IssueCluster(
                    cluster_id="1",
                    issues=[MagicMock(file_path="payments.py")],
                    files=frozenset(["payments.py"]),
                ),
            ]

            result = await engine._handle_verdict_rework(review_step)

            assert result is True
            mock_dispatch.assert_called_once()
            # Verify exactly 2 clusters were passed
            call_args = mock_dispatch.call_args
            assert len(call_args.args[0]) == 2

    @pytest.mark.asyncio
    async def test_three_clusters_records_correct_telemetry(
        self, review_workflow, run_state, workspace, review_step
    ):
        """AC-008: RunState.parallel_fixer_rounds records agents_spawned and total_cost."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=True)

        _write_review_artifact(workspace, [
            {"severity": "critical", "file_path": "auth.py", "description": "Bug 1"},
            {"severity": "major", "file_path": "payments.py", "description": "Bug 2"},
            {"severity": "major", "file_path": "orders.py", "description": "Bug 3"},
        ])

        dispatch_result = ParallelFixerResult(
            clusters_dispatched=3,
            agents_succeeded=["0", "1", "2"],
            agents_failed=[],
            total_cost_usd=1.50,  # Sum of all 3 agents
            merge_warnings=[],
        )

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=dispatch_result,
        ), patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            mock_cluster.return_value = [
                IssueCluster(cluster_id="0", issues=[MagicMock()], files=frozenset(["auth.py"])),
                IssueCluster(cluster_id="1", issues=[MagicMock()], files=frozenset(["payments.py"])),
                IssueCluster(cluster_id="2", issues=[MagicMock()], files=frozenset(["orders.py"])),
            ]

            await engine._handle_verdict_rework(review_step)

            # Verify telemetry record
            assert len(run_state.parallel_fixer_rounds) == 1
            record = run_state.parallel_fixer_rounds[0]
            assert record.agents_spawned == 3
            assert record.agents_succeeded == 3
            assert record.agents_failed == 0
            assert record.total_cost_usd == 1.50
            assert record.clusters_detected == 3
            assert record.cycle_index == 0


# ---------------------------------------------------------------------------
# Tests: REQ-005 — fallback to single-agent path
# ---------------------------------------------------------------------------


class TestSingleAgentFallback:
    """REQ-005: single cluster or parallel_fixers=False uses single-agent path."""

    @pytest.mark.asyncio
    async def test_single_cluster_uses_single_agent(
        self, review_workflow, run_state, workspace, review_step
    ):
        """Single cluster → no parallel dispatch, uses invoke_agent directly."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=True)

        _write_review_artifact(workspace, [
            {"severity": "critical", "file_path": "auth.py", "description": "Bug 1"},
            {"severity": "major", "file_path": "auth.py", "description": "Bug 2"},
        ])

        mock_result = MagicMock(success=True, cost_usd=0.25, output="Fixed")

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch(
            "orchestrator.workflow_engine.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_invoke, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            # Single cluster (both issues share auth.py)
            mock_cluster.return_value = [
                IssueCluster(
                    cluster_id="0",
                    issues=[MagicMock(), MagicMock()],
                    files=frozenset(["auth.py"]),
                ),
            ]

            result = await engine._handle_verdict_rework(review_step)

            assert result is True
            mock_dispatch.assert_not_called()
            mock_invoke.assert_called_once()

    @pytest.mark.asyncio
    async def test_parallel_fixers_false_uses_single_agent(
        self, review_workflow, run_state, workspace, review_step
    ):
        """AC-003: parallel_fixers=False with 4 independent issues → 1 agent invocation."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=False)

        _write_review_artifact(workspace, [
            {"severity": "major", "file_path": "a.py", "description": "Bug 1"},
            {"severity": "major", "file_path": "b.py", "description": "Bug 2"},
            {"severity": "major", "file_path": "c.py", "description": "Bug 3"},
            {"severity": "major", "file_path": "d.py", "description": "Bug 4"},
        ])

        mock_result = MagicMock(success=True, cost_usd=0.30, output="Fixed all")

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch(
            "orchestrator.workflow_engine.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_invoke, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            # Even though 4 clusters exist, parallel_fixers=False → single agent
            mock_cluster.return_value = [
                IssueCluster(cluster_id="0", issues=[MagicMock()], files=frozenset(["a.py"])),
                IssueCluster(cluster_id="1", issues=[MagicMock()], files=frozenset(["b.py"])),
                IssueCluster(cluster_id="2", issues=[MagicMock()], files=frozenset(["c.py"])),
                IssueCluster(cluster_id="3", issues=[MagicMock()], files=frozenset(["d.py"])),
            ]

            result = await engine._handle_verdict_rework(review_step)

            assert result is True
            mock_dispatch.assert_not_called()
            mock_invoke.assert_called_once()


# ---------------------------------------------------------------------------
# Tests: REQ-013 — fix-cycle counter incremented by exactly 1
# ---------------------------------------------------------------------------


class TestFixCycleCounter:
    """REQ-013: Fix-cycle counter incremented by exactly 1 regardless of agent count."""

    @pytest.mark.asyncio
    async def test_parallel_dispatch_increments_cycle_by_one(
        self, review_workflow, run_state, workspace, review_step
    ):
        """Multiple parallel agents still consume only 1 rework cycle."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=True)

        # First cycle: write rejected review
        _write_review_artifact(workspace, [
            {"severity": "critical", "file_path": "auth.py", "description": "Bug 1"},
            {"severity": "major", "file_path": "payments.py", "description": "Bug 2"},
        ])

        dispatch_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=0.50,
            merge_warnings=[],
        )

        reeval_calls = []

        async def mock_reeval(*args, **kwargs):
            reeval_calls.append(1)
            return "completed"

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=dispatch_result,
        ), patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch.object(
            engine, "_invoke_verdict_reeval", side_effect=mock_reeval,
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            mock_cluster.return_value = [
                IssueCluster(cluster_id="0", issues=[MagicMock()], files=frozenset(["auth.py"])),
                IssueCluster(cluster_id="1", issues=[MagicMock()], files=frozenset(["payments.py"])),
            ]

            result = await engine._handle_verdict_rework(review_step)

            assert result is True
            # Re-eval was called exactly once = 1 cycle consumed
            assert len(reeval_calls) == 1

    @pytest.mark.asyncio
    async def test_parallel_round_record_cycle_index_is_zero_for_first_cycle(
        self, review_workflow, run_state, workspace, review_step
    ):
        """The cycle_index in the record should be 0 for the first rework cycle."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=True)

        _write_review_artifact(workspace, [
            {"severity": "critical", "file_path": "auth.py", "description": "Bug"},
            {"severity": "critical", "file_path": "db.py", "description": "Bug"},
        ])

        dispatch_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=0.40,
            merge_warnings=[],
        )

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=dispatch_result,
        ), patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            mock_cluster.return_value = [
                IssueCluster(cluster_id="0", issues=[MagicMock()], files=frozenset(["auth.py"])),
                IssueCluster(cluster_id="1", issues=[MagicMock()], files=frozenset(["db.py"])),
            ]

            await engine._handle_verdict_rework(review_step)

            record = run_state.parallel_fixer_rounds[0]
            assert record.cycle_index == 0


# ---------------------------------------------------------------------------
# Tests: cost tracking
# ---------------------------------------------------------------------------


class TestCostTracking:
    """Verify total_cost_usd is accumulated correctly."""

    @pytest.mark.asyncio
    async def test_parallel_dispatch_cost_added_to_state(
        self, review_workflow, run_state, workspace, review_step
    ):
        """Parallel dispatch cost is added to state.total_cost_usd."""
        engine = _make_engine(review_workflow, run_state, workspace, parallel_fixers=True)
        initial_cost = run_state.total_cost_usd

        _write_review_artifact(workspace, [
            {"severity": "critical", "file_path": "auth.py", "description": "Bug"},
            {"severity": "critical", "file_path": "pay.py", "description": "Bug"},
        ])

        dispatch_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=0.75,
            merge_warnings=[],
        )

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=dispatch_result,
        ), patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            mock_cluster.return_value = [
                IssueCluster(cluster_id="0", issues=[MagicMock()], files=frozenset(["auth.py"])),
                IssueCluster(cluster_id="1", issues=[MagicMock()], files=frozenset(["pay.py"])),
            ]

            await engine._handle_verdict_rework(review_step)

            assert run_state.total_cost_usd == initial_cost + 0.75
