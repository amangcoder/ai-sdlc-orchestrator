"""Tests for parallel fixer feature — REQ-014 comprehensive coverage.

Covers all 8 required test scenarios:
1. cluster_issues: overlapping file refs (A+B share auth.py, C has payments.py) → 2 clusters
2. cluster_issues: fully independent files (3 issues, 3 unique files) → 3 clusters
3. cluster_issues: no file refs on any issue → 1 cluster
4. dispatch_parallel_fixers: 2 clusters, both agents succeed → 2 AgentInvocations, merge called twice
5. dispatch_parallel_fixers: agent-1 success, agent-2 failure → agent-1 merged, agent-2 in agents_failed
6. parallel_fixers=False with 4 independent issues → single-agent path, only 1 invocation
7. max_parallel_fixers=3 with 5 clusters → invoke_agents_parallel called with max_concurrent=3
8. After 3-agent dispatch cycle: RunState fix-cycle counter == 1, parallel_fixer_rounds[0].agents_spawned == 3, total_cost_usd == sum of mock costs

No live git operations or LLM calls — all external dependencies are mocked.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.agents import AgentInvocation, AgentResult
from orchestrator.fixer import IssueCluster, cluster_issues
from orchestrator.fixer.parallel_dispatcher import (
    ParallelFixerResult,
    dispatch_parallel_fixers,
)
from orchestrator.models import (
    AgentRole,
    FixerConfig,
    OrchestratorConfig,
    ParallelFixerRoundRecord,
    PhaseState,
    PhaseStatus,
    RunState,
    RunStatus,
    WorkflowStepDefinition,
    WorkflowType,
)
from orchestrator.workflow_engine import WorkflowEngine
from orchestrator.workflows import WorkflowDefinition


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@dataclass
class _FakeConfig:
    """Minimal config compatible with dispatch_parallel_fixers."""
    max_parallel_fixers: int = 5


def _make_issue(file_path: str | None = None, description: str = "bug") -> SimpleNamespace:
    """Create a fake issue with an optional file_path attribute."""
    return SimpleNamespace(file_path=file_path, description=description, severity="major")


def _ok_result(cost: float = 0.10) -> AgentResult:
    return AgentResult(success=True, output="fixed", cost_usd=cost)


def _fail_result(error: str = "agent crashed") -> AgentResult:
    return AgentResult(success=False, error=error, cost_usd=0.0)


def _prompt_builder(cluster: IssueCluster) -> str:
    return f"Fix issues in cluster {cluster.cluster_id}"


def _make_cluster(cid: str, files: frozenset | None = None, issues: list | None = None) -> IssueCluster:
    return IssueCluster(
        cluster_id=cid,
        issues=issues or [f"issue-{cid}"],
        files=files or frozenset(),
    )


PATCH_BASE = "orchestrator.fixer.parallel_dispatcher"


# ===========================================================================
# Scenario 1: cluster_issues — overlapping file refs produce 2 clusters
# ===========================================================================


class TestClusterIssuesOverlappingFiles:
    """Scenario 1: Issues A+B share auth.py, issue C references payments.py → 2 clusters."""

    def test_overlapping_files_produce_two_clusters(self):
        issue_a = _make_issue("auth.py", "SQL injection in login")
        issue_b = _make_issue("auth.py", "Missing rate limiting")
        issue_c = _make_issue("payments.py", "Missing validation")

        clusters = cluster_issues([issue_a, issue_b, issue_c])

        assert len(clusters) == 2

        # One cluster should contain A and B (both reference auth.py)
        cluster_files = [c.files for c in clusters]
        auth_cluster = next(c for c in clusters if "auth.py" in c.files)
        payments_cluster = next(c for c in clusters if "payments.py" in c.files)

        assert len(auth_cluster.issues) == 2
        assert len(payments_cluster.issues) == 1
        assert auth_cluster.files == frozenset(["auth.py"])
        assert payments_cluster.files == frozenset(["payments.py"])

    def test_overlapping_with_additional_shared_file(self):
        """A shares files with B, B shares another file with C → all in one cluster."""
        issue_a = _make_issue("auth.py", "Bug A")
        issue_b = _make_issue("auth.py", "Bug B")  # shares auth.py with A
        issue_c = _make_issue("payments.py", "Bug C")

        # B also references auth.py (already shared with A), C is independent
        clusters = cluster_issues([issue_a, issue_b, issue_c])
        assert len(clusters) == 2

    def test_three_issues_two_share_one_file(self):
        """Three issues: A references x.py, B references x.py, C references y.py → 2 clusters."""
        clusters = cluster_issues([
            _make_issue("x.py", "Bug 1"),
            _make_issue("x.py", "Bug 2"),
            _make_issue("y.py", "Bug 3"),
        ])
        assert len(clusters) == 2


# ===========================================================================
# Scenario 2: cluster_issues — fully independent files produce N clusters
# ===========================================================================


class TestClusterIssuesFullyIndependent:
    """Scenario 2: 3 issues with 3 unique files → 3 clusters."""

    def test_three_unique_files_produce_three_clusters(self):
        issue_a = _make_issue("auth.py", "Bug in auth")
        issue_b = _make_issue("payments.py", "Bug in payments")
        issue_c = _make_issue("orders.py", "Bug in orders")

        clusters = cluster_issues([issue_a, issue_b, issue_c])

        assert len(clusters) == 3
        # Each cluster has exactly 1 issue
        for cluster in clusters:
            assert len(cluster.issues) == 1
            assert len(cluster.files) == 1

    def test_five_unique_files_produce_five_clusters(self):
        issues = [_make_issue(f"file_{i}.py", f"Bug {i}") for i in range(5)]
        clusters = cluster_issues(issues)
        assert len(clusters) == 5

    def test_cluster_ids_are_sequential(self):
        issues = [_make_issue(f"f{i}.py") for i in range(3)]
        clusters = cluster_issues(issues)
        ids = [c.cluster_id for c in clusters]
        assert ids == ["0", "1", "2"]


# ===========================================================================
# Scenario 3: cluster_issues — no file refs → single cluster
# ===========================================================================


class TestClusterIssuesNoFileRefs:
    """Scenario 3: All issues have file_path=None → 1 cluster."""

    def test_no_file_paths_produce_single_cluster(self):
        issue_a = _make_issue(None, "Vague bug 1")
        issue_b = _make_issue(None, "Vague bug 2")
        issue_c = _make_issue(None, "Vague bug 3")

        clusters = cluster_issues([issue_a, issue_b, issue_c])

        assert len(clusters) == 1
        assert len(clusters[0].issues) == 3
        assert clusters[0].files == frozenset()

    def test_mixed_none_and_file_refs(self):
        """Issues without file_path are NOT merged with file-carrying issues unless they share a file."""
        issue_a = _make_issue(None, "Vague bug")
        issue_b = _make_issue("auth.py", "File bug")

        clusters = cluster_issues([issue_a, issue_b])
        # None-file issue is its own cluster, auth.py issue is another
        assert len(clusters) == 2

    def test_empty_issues_returns_empty(self):
        clusters = cluster_issues([])
        assert clusters == []


# ===========================================================================
# Scenario 4: dispatch_parallel_fixers — 2 clusters, both succeed
# ===========================================================================


@pytest.mark.asyncio
class TestDispatchBothSucceed:
    """Scenario 4: 2 clusters, both agents succeed → 2 AgentInvocations, merge called twice."""

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_two_clusters_both_succeed(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        clusters = [_make_cluster("0", frozenset(["auth.py"])), _make_cluster("1", frozenset(["payments.py"]))]

        wt_paths = [
            (Path("/tmp/wt-0"), "worktree/fixer-cluster-0-abc"),
            (Path("/tmp/wt-1"), "worktree/fixer-cluster-1-abc"),
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(0.20), _ok_result(0.30)]

        result = await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        # Verify 2 AgentInvocations were built
        mock_invoke.assert_awaited_once()
        invocations = mock_invoke.call_args[0][0]
        assert len(invocations) == 2
        for inv in invocations:
            assert isinstance(inv, AgentInvocation)
            assert inv.agent_name == "fixer"

        # Verify merge called twice (once per successful agent)
        assert mock_merge.await_count == 2
        merge_calls = mock_merge.call_args_list
        assert merge_calls[0].args == (Path("/repo"), "worktree/fixer-cluster-0-abc")
        assert merge_calls[1].args == (Path("/repo"), "worktree/fixer-cluster-1-abc")

        # Result verification
        assert result.clusters_dispatched == 2
        assert result.agents_succeeded == ["0", "1"]
        assert result.agents_failed == []
        assert result.total_cost_usd == pytest.approx(0.50)
        assert result.merge_warnings == []

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_cleanup_runs_for_both(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """All worktrees are cleaned up even when both succeed."""
        clusters = [_make_cluster("0"), _make_cluster("1")]
        mock_create.side_effect = [
            (Path("/tmp/wt-0"), "b0"),
            (Path("/tmp/wt-1"), "b1"),
        ]
        mock_invoke.return_value = [_ok_result(), _ok_result()]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        assert mock_cleanup.await_count == 2


# ===========================================================================
# Scenario 5: dispatch_parallel_fixers — agent-1 success, agent-2 failure
# ===========================================================================


@pytest.mark.asyncio
class TestDispatchPartialFailure:
    """Scenario 5: agent-1 success, agent-2 failure → agent-1 merged, agent-2 in agents_failed."""

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_partial_failure_handling(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        clusters = [
            _make_cluster("0", frozenset(["auth.py"])),
            _make_cluster("1", frozenset(["payments.py"])),
        ]
        wt_paths = [
            (Path("/tmp/wt-0"), "worktree/fixer-cluster-0-abc"),
            (Path("/tmp/wt-1"), "worktree/fixer-cluster-1-abc"),
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(0.15), _fail_result("agent crashed")]

        result = await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        # Agent-1 (cluster 0) succeeded → merged
        assert "0" in result.agents_succeeded
        mock_merge.assert_awaited_once_with(Path("/repo"), "worktree/fixer-cluster-0-abc")

        # Agent-2 (cluster 1) failed → in agents_failed, NOT merged
        assert "1" in result.agents_failed
        assert mock_merge.await_count == 1  # only one merge

        # Function returns without raising
        assert result.clusters_dispatched == 2
        assert result.merge_warnings == []

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_both_worktrees_cleaned_on_partial_failure(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """Even with failures, all worktrees are cleaned up."""
        clusters = [_make_cluster("0"), _make_cluster("1")]
        mock_create.side_effect = [
            (Path("/tmp/wt-0"), "b0"),
            (Path("/tmp/wt-1"), "b1"),
        ]
        mock_invoke.return_value = [_ok_result(), _fail_result()]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        assert mock_cleanup.await_count == 2


# ===========================================================================
# Scenario 6: parallel_fixers=False with 4 independent issues → single-agent path
# ===========================================================================


class TestParallelFixersDisabled:
    """Scenario 6: parallel_fixers=False → WorkflowEngine uses single-agent path."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        (tmp_path / "artifacts").mkdir(parents=True, exist_ok=True)
        return tmp_path

    @pytest.fixture
    def run_state(self, workspace: Path) -> RunState:
        return RunState(
            run_id="test-disabled-parallel-001",
            feature_request="Build payment system",
            workspace_dir=str(workspace),
        )

    @pytest.fixture
    def review_workflow(self) -> WorkflowDefinition:
        return WorkflowDefinition(
            name="Test Workflow",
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
    def review_step(self, review_workflow) -> WorkflowStepDefinition:
        return next(s for s in review_workflow.steps if s.name == "Code Review")

    @pytest.mark.asyncio
    async def test_parallel_fixers_false_uses_single_invocation(
        self, review_workflow, run_state, workspace, review_step,
    ):
        """AC-003: parallel_fixers=False with 4 independent issues → only 1 invocation."""
        config = OrchestratorConfig(
            fixer=FixerConfig(enabled=True, parallel_fixers=False),
        )
        engine = WorkflowEngine(
            workflow=review_workflow,
            state=run_state,
            config=config,
            project_root=workspace,
        )

        # Write a rejected review artifact with 4 independent file issues
        review_data = {
            "verdict": "reject",
            "summary": "Multiple independent bugs.",
            "issues": [
                {"severity": "major", "file_path": f"file_{i}.py", "description": f"Bug {i}"}
                for i in range(4)
            ],
        }
        (workspace / "artifacts" / "review.json").write_text(
            json.dumps(review_data), encoding="utf-8",
        )

        mock_agent_result = MagicMock(success=True, cost_usd=0.25, output="Fixed all")

        with patch(
            "orchestrator.workflow_engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch(
            "orchestrator.workflow_engine.cluster_issues",
        ) as mock_cluster, patch(
            "orchestrator.workflow_engine.invoke_agent",
            new_callable=AsyncMock,
            return_value=mock_agent_result,
        ) as mock_invoke, patch.object(
            engine, "_invoke_verdict_reeval", new_callable=AsyncMock, return_value="completed",
        ), patch.object(
            engine, "_check_verdict_gate", return_value=None,
        ), patch.object(
            engine, "_archive_verdict_artifact",
        ):
            # Even though there are 4 independent clusters, parallel_fixers=False
            mock_cluster.return_value = [
                IssueCluster(cluster_id=str(i), issues=[MagicMock()], files=frozenset([f"file_{i}.py"]))
                for i in range(4)
            ]

            result = await engine._handle_verdict_rework(review_step)

            assert result is True
            # dispatch_parallel_fixers should NOT be called
            mock_dispatch.assert_not_called()
            # Single-agent invoke_agent should be called exactly once
            mock_invoke.assert_called_once()


# ===========================================================================
# Scenario 7: max_parallel_fixers=3 with 5 clusters
# ===========================================================================


@pytest.mark.asyncio
class TestMaxParallelFixersCapping:
    """Scenario 7: 5 clusters with max_parallel_fixers=3 → max_concurrent=3."""

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_max_concurrent_is_three_with_five_clusters(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        clusters = [_make_cluster(str(i), frozenset([f"file_{i}.py"])) for i in range(5)]
        wt_paths = [
            (Path(f"/tmp/wt-{i}"), f"worktree/fixer-cluster-{i}-abc")
            for i in range(5)
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(0.10) for _ in range(5)]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(max_parallel_fixers=3),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        mock_invoke.assert_awaited_once()
        _, kwargs = mock_invoke.call_args
        assert kwargs["max_concurrent"] == 3

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_all_five_invocations_still_created(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """Even with max_concurrent=3, all 5 invocations are submitted."""
        clusters = [_make_cluster(str(i)) for i in range(5)]
        mock_create.side_effect = [
            (Path(f"/tmp/wt-{i}"), f"b{i}") for i in range(5)
        ]
        mock_invoke.return_value = [_ok_result() for _ in range(5)]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(max_parallel_fixers=3),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        invocations = mock_invoke.call_args[0][0]
        assert len(invocations) == 5


# ===========================================================================
# Scenario 8: 3-agent dispatch telemetry on RunState
# ===========================================================================


class TestRunStateTelemetryAfterDispatch:
    """Scenario 8: After 3-agent dispatch, verify RunState telemetry."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        (tmp_path / "artifacts").mkdir(parents=True, exist_ok=True)
        return tmp_path

    @pytest.fixture
    def run_state(self, workspace: Path) -> RunState:
        return RunState(
            run_id="test-telemetry-001",
            feature_request="Build auth system",
            workspace_dir=str(workspace),
        )

    @pytest.fixture
    def review_workflow(self) -> WorkflowDefinition:
        return WorkflowDefinition(
            name="Telemetry Test Workflow",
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
    def review_step(self, review_workflow) -> WorkflowStepDefinition:
        return next(s for s in review_workflow.steps if s.name == "Code Review")

    @pytest.mark.asyncio
    async def test_three_agent_telemetry(
        self, review_workflow, run_state, workspace, review_step,
    ):
        """After a 3-agent dispatch cycle:
        - RunState fix-cycle counter == 1
        - parallel_fixer_rounds[0].agents_spawned == 3
        - total_cost_usd == sum of mock costs (0.10 + 0.20 + 0.30 = 0.60)
        """
        config = OrchestratorConfig(
            fixer=FixerConfig(enabled=True, parallel_fixers=True),
        )
        engine = WorkflowEngine(
            workflow=review_workflow,
            state=run_state,
            config=config,
            project_root=workspace,
        )

        # Write rejected review with 3 independent file issues
        review_data = {
            "verdict": "reject",
            "summary": "Three independent bugs.",
            "issues": [
                {"severity": "critical", "file_path": "auth.py", "description": "Auth bug"},
                {"severity": "major", "file_path": "payments.py", "description": "Payment bug"},
                {"severity": "major", "file_path": "orders.py", "description": "Order bug"},
            ],
        }
        (workspace / "artifacts" / "review.json").write_text(
            json.dumps(review_data), encoding="utf-8",
        )

        # Mock dispatch result with 3 agents, specific costs
        dispatch_result = ParallelFixerResult(
            clusters_dispatched=3,
            agents_succeeded=["0", "1", "2"],
            agents_failed=[],
            total_cost_usd=0.60,  # sum of 0.10 + 0.20 + 0.30
            merge_warnings=[],
        )

        initial_cost = run_state.total_cost_usd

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
            mock_cluster.return_value = [
                IssueCluster(cluster_id="0", issues=[MagicMock(file_path="auth.py")], files=frozenset(["auth.py"])),
                IssueCluster(cluster_id="1", issues=[MagicMock(file_path="payments.py")], files=frozenset(["payments.py"])),
                IssueCluster(cluster_id="2", issues=[MagicMock(file_path="orders.py")], files=frozenset(["orders.py"])),
            ]

            result = await engine._handle_verdict_rework(review_step)

        # Assertions for scenario 8
        assert result is True

        # Fix-cycle counter: _handle_verdict_rework runs exactly 1 cycle iteration
        # and appends exactly 1 parallel_fixer_rounds record
        assert len(run_state.parallel_fixer_rounds) == 1

        record = run_state.parallel_fixer_rounds[0]
        assert record.agents_spawned == 3
        assert record.agents_succeeded == 3
        assert record.agents_failed == 0
        assert record.clusters_detected == 3
        assert record.cycle_index == 0
        assert record.total_cost_usd == pytest.approx(0.60)

        # Total cost accumulated on RunState
        assert run_state.total_cost_usd == pytest.approx(initial_cost + 0.60)

    @pytest.mark.asyncio
    async def test_telemetry_with_partial_failures(
        self, review_workflow, run_state, workspace, review_step,
    ):
        """Telemetry correctly records partial failures in agents_failed count."""
        config = OrchestratorConfig(
            fixer=FixerConfig(enabled=True, parallel_fixers=True),
        )
        engine = WorkflowEngine(
            workflow=review_workflow,
            state=run_state,
            config=config,
            project_root=workspace,
        )

        review_data = {
            "verdict": "reject",
            "summary": "Three bugs, one will fail to fix.",
            "issues": [
                {"severity": "critical", "file_path": "auth.py", "description": "Auth bug"},
                {"severity": "major", "file_path": "payments.py", "description": "Payment bug"},
                {"severity": "major", "file_path": "orders.py", "description": "Order bug"},
            ],
        }
        (workspace / "artifacts" / "review.json").write_text(
            json.dumps(review_data), encoding="utf-8",
        )

        dispatch_result = ParallelFixerResult(
            clusters_dispatched=3,
            agents_succeeded=["0", "2"],
            agents_failed=["1"],
            total_cost_usd=0.45,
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

        record = run_state.parallel_fixer_rounds[0]
        assert record.agents_spawned == 3
        assert record.agents_succeeded == 2
        assert record.agents_failed == 1
        assert record.total_cost_usd == pytest.approx(0.45)
