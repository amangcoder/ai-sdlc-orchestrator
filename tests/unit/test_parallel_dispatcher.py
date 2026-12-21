"""Unit tests for orchestrator.fixer.parallel_dispatcher."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.agents import AgentInvocation, AgentResult
from orchestrator.fixer.issue_clusterer import IssueCluster
from orchestrator.fixer.parallel_dispatcher import (
    ParallelFixerResult,
    dispatch_parallel_fixers,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@dataclass
class _FakeConfig:
    max_parallel_fixers: int = 5


def _make_cluster(cid: str, files: frozenset | None = None) -> IssueCluster:
    return IssueCluster(
        cluster_id=cid,
        issues=[f"issue-{cid}"],
        files=files or frozenset(),
    )


def _ok_result(cost: float = 0.10) -> AgentResult:
    return AgentResult(success=True, output="fixed", cost_usd=cost)


def _fail_result(error: str = "agent crashed") -> AgentResult:
    return AgentResult(success=False, error=error)


def _prompt_builder(cluster: IssueCluster) -> str:
    return f"Fix issues in cluster {cluster.cluster_id}"


# ---------------------------------------------------------------------------
# ParallelFixerResult dataclass
# ---------------------------------------------------------------------------

class TestParallelFixerResult:
    def test_default_values(self):
        r = ParallelFixerResult()
        assert r.clusters_dispatched == 0
        assert r.agents_succeeded == []
        assert r.agents_failed == []
        assert r.total_cost_usd == 0.0
        assert r.merge_warnings == []

    def test_custom_values(self):
        r = ParallelFixerResult(
            clusters_dispatched=3,
            agents_succeeded=["0", "1"],
            agents_failed=["2"],
            total_cost_usd=0.30,
            merge_warnings=["conflict on file X"],
        )
        assert r.clusters_dispatched == 3
        assert len(r.agents_succeeded) == 2
        assert len(r.agents_failed) == 1
        assert r.total_cost_usd == pytest.approx(0.30)


# ---------------------------------------------------------------------------
# dispatch_parallel_fixers
# ---------------------------------------------------------------------------

PATCH_BASE = "orchestrator.fixer.parallel_dispatcher"


@pytest.mark.asyncio
class TestDispatchParallelFixers:
    """Core dispatch tests."""

    async def test_empty_clusters_returns_empty_result(self):
        result = await dispatch_parallel_fixers(
            clusters=[],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )
        assert result.clusters_dispatched == 0
        assert result.agents_succeeded == []

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_single_cluster_success(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """One cluster, agent succeeds, merge succeeds."""
        wt_dir = Path("/tmp/wt-0")
        branch = "worktree/fixer-cluster-0-abc"
        mock_create.return_value = (wt_dir, branch)
        mock_invoke.return_value = [_ok_result(0.15)]

        result = await dispatch_parallel_fixers(
            clusters=[_make_cluster("0")],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        assert result.clusters_dispatched == 1
        assert result.agents_succeeded == ["0"]
        assert result.agents_failed == []
        assert result.total_cost_usd == pytest.approx(0.15)
        assert result.merge_warnings == []

        # Verify merge was called for the successful agent
        mock_merge.assert_awaited_once_with(Path("/repo"), branch)
        # Verify cleanup always runs
        mock_cleanup.assert_awaited_once()

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_builds_one_invocation_per_cluster(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """REQ-002: One AgentInvocation per cluster passed to invoke_agents_parallel."""
        clusters = [_make_cluster("0"), _make_cluster("1"), _make_cluster("2")]

        wt_paths = [
            (Path(f"/tmp/wt-{i}"), f"worktree/fixer-cluster-{i}-abc")
            for i in range(3)
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result() for _ in range(3)]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        # invoke_agents_parallel should be called once with 3 invocations
        mock_invoke.assert_awaited_once()
        invocations = mock_invoke.call_args[0][0]
        assert len(invocations) == 3
        for inv in invocations:
            assert isinstance(inv, AgentInvocation)
            assert inv.agent_name == "fixer"

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_invocation_cwd_is_worktree_path(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """REQ-003: Each AgentInvocation uses the cluster's worktree path as cwd."""
        wt_dir = Path("/tmp/wt-isolated")
        mock_create.return_value = (wt_dir, "worktree/branch")
        mock_invoke.return_value = [_ok_result()]

        await dispatch_parallel_fixers(
            clusters=[_make_cluster("0")],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        invocations = mock_invoke.call_args[0][0]
        assert invocations[0].project_root == str(wt_dir)

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_merge_conflict_returns_warning_not_raise(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """REQ-004: Merge conflicts are caught and returned as warnings, not raised."""
        mock_create.return_value = (Path("/tmp/wt"), "worktree/branch")
        mock_invoke.return_value = [_ok_result()]
        mock_merge.side_effect = Exception("CONFLICT (content): merge conflict in foo.py")

        result = await dispatch_parallel_fixers(
            clusters=[_make_cluster("0")],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        # Should NOT raise — returns normally
        assert result.clusters_dispatched == 1
        assert result.agents_failed == ["0"]
        assert len(result.merge_warnings) == 1
        assert "merge conflict" in result.merge_warnings[0].lower()

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_failed_agent_does_not_block_successful_agent(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """REQ-007: When agent-2 fails, agent-1's changes are still merged."""
        wt_paths = [
            (Path("/tmp/wt-0"), "worktree/fixer-cluster-0-abc"),
            (Path("/tmp/wt-1"), "worktree/fixer-cluster-1-abc"),
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(0.10), _fail_result("crash")]

        result = await dispatch_parallel_fixers(
            clusters=[_make_cluster("0"), _make_cluster("1")],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        # Agent-1 (cluster 0) succeeds and is merged
        assert "0" in result.agents_succeeded
        # Agent-2 (cluster 1) fails but doesn't block
        assert "1" in result.agents_failed
        # Function returns normally
        assert result.clusters_dispatched == 2

        # Merge called only for the successful agent
        mock_merge.assert_awaited_once_with(
            Path("/repo"), "worktree/fixer-cluster-0-abc"
        )

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_max_concurrent_capped_by_max_parallel_fixers(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """AC-004: 5 clusters with max_parallel_fixers=3 → max_concurrent=3."""
        clusters = [_make_cluster(str(i)) for i in range(5)]
        wt_paths = [
            (Path(f"/tmp/wt-{i}"), f"worktree/fixer-cluster-{i}-abc")
            for i in range(5)
        ]
        mock_create.side_effect = wt_paths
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

        mock_invoke.assert_awaited_once()
        _, kwargs = mock_invoke.call_args
        assert kwargs["max_concurrent"] == 3

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_two_successful_agents_both_merged_sequentially(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """AC-007: Two successful non-overlapping agents both have their worktrees merged sequentially."""
        wt_paths = [
            (Path("/tmp/wt-0"), "worktree/fixer-cluster-0-abc"),
            (Path("/tmp/wt-1"), "worktree/fixer-cluster-1-abc"),
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(0.05), _ok_result(0.10)]

        result = await dispatch_parallel_fixers(
            clusters=[_make_cluster("0"), _make_cluster("1")],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        assert result.agents_succeeded == ["0", "1"]
        assert result.agents_failed == []
        assert result.total_cost_usd == pytest.approx(0.15)

        # Both branches merged, in order
        assert mock_merge.await_count == 2
        calls = mock_merge.call_args_list
        assert calls[0].args == (Path("/repo"), "worktree/fixer-cluster-0-abc")
        assert calls[1].args == (Path("/repo"), "worktree/fixer-cluster-1-abc")

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_cleanup_runs_for_all_worktrees(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """All worktrees cleaned up regardless of success/failure."""
        wt_paths = [
            (Path("/tmp/wt-0"), "worktree/b0"),
            (Path("/tmp/wt-1"), "worktree/b1"),
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(), _fail_result()]

        await dispatch_parallel_fixers(
            clusters=[_make_cluster("0"), _make_cluster("1")],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        # Both worktrees should be cleaned up
        assert mock_cleanup.await_count == 2

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_total_cost_sums_all_agents(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """Total cost aggregates cost_usd from all agents (success and failure)."""
        wt_paths = [
            (Path(f"/tmp/wt-{i}"), f"worktree/b{i}")
            for i in range(3)
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [
            _ok_result(0.10),
            _fail_result(),  # cost_usd defaults to 0.0
            _ok_result(0.25),
        ]

        result = await dispatch_parallel_fixers(
            clusters=[_make_cluster(str(i)) for i in range(3)],
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        assert result.total_cost_usd == pytest.approx(0.35)

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_prompt_builder_called_per_cluster(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """Prompt builder is invoked once per cluster with the cluster object."""
        builder = MagicMock(side_effect=lambda c: f"prompt-{c.cluster_id}")

        clusters = [_make_cluster("a"), _make_cluster("b")]
        wt_paths = [
            (Path(f"/tmp/wt-{i}"), f"worktree/b{i}")
            for i in range(2)
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(), _ok_result()]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=builder,
            run_logger=MagicMock(),
        )

        assert builder.call_count == 2
        invocations = mock_invoke.call_args[0][0]
        assert invocations[0].prompt == "prompt-a"
        assert invocations[1].prompt == "prompt-b"

    @patch(f"{PATCH_BASE}._cleanup_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._merge_worktree_async", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}.invoke_agents_parallel", new_callable=AsyncMock)
    @patch(f"{PATCH_BASE}._create_worktree_async", new_callable=AsyncMock)
    async def test_max_concurrent_capped_by_cluster_count(
        self, mock_create, mock_invoke, mock_merge, mock_cleanup,
    ):
        """When clusters < max_parallel_fixers, max_concurrent = len(clusters)."""
        clusters = [_make_cluster("0"), _make_cluster("1")]
        wt_paths = [
            (Path(f"/tmp/wt-{i}"), f"worktree/b{i}")
            for i in range(2)
        ]
        mock_create.side_effect = wt_paths
        mock_invoke.return_value = [_ok_result(), _ok_result()]

        await dispatch_parallel_fixers(
            clusters=clusters,
            config=_FakeConfig(max_parallel_fixers=10),
            project_root=Path("/repo"),
            workspace=Path("/ws"),
            state=MagicMock(),
            prompt_builder=_prompt_builder,
            run_logger=MagicMock(),
        )

        _, kwargs = mock_invoke.call_args
        assert kwargs["max_concurrent"] == 2  # min(2, 10)


# ---------------------------------------------------------------------------
# Exports from __init__
# ---------------------------------------------------------------------------

class TestExports:
    def test_parallel_fixer_result_importable_from_package(self):
        from orchestrator.fixer import ParallelFixerResult
        assert ParallelFixerResult is not None

    def test_dispatch_parallel_fixers_importable_from_package(self):
        from orchestrator.fixer import dispatch_parallel_fixers
        assert callable(dispatch_parallel_fixers)
