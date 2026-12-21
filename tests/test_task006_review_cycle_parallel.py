"""Tests for TASK-006: Parallel fixer dispatch in legacy engine _handle_review_cycle.

Verifies that:
- REQ-012: _handle_review_cycle invokes parallel dispatch under the same conditions
           as WorkflowEngine._handle_verdict_rework.
- AC-009:  Legacy engine path with multiple independent-file issues produces parallel
           agent invocations identical in structure to the workflow engine path.
- Cycle counter is incremented by exactly 1 per round.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.engine import OrchestratorEngine
from orchestrator.fixer import IssueCluster, cluster_issues
from orchestrator.fixer.parallel_dispatcher import ParallelFixerResult
from orchestrator.models import (
    FixerConfig,
    OrchestratorConfig,
    ParallelFixerRoundRecord,
    PhaseState,
    PhaseStatus,
    ReviewVerdict,
    RunState,
    RunStatus,
    WorkflowType,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_review_data(
    verdict: str = "reject",
    issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a minimal review.json payload."""
    if issues is None:
        issues = []
    return {
        "verdict": verdict,
        "issues": issues,
        "summary": "Review with issues for testing parallel fixer dispatch.",
    }


def _make_issue(file: str | None, description: str = "bug") -> dict[str, Any]:
    return {
        "severity": "major",
        "file": file,
        "description": description,
        "line": 10,
        "suggestion": "fix it",
    }


def _build_engine(
    *,
    parallel_fixers: bool = True,
    max_parallel_fixers: int = 5,
    dry_run: bool = False,
) -> OrchestratorEngine:
    """Create an OrchestratorEngine with the fixer config set."""
    config = OrchestratorConfig(
        fixer=FixerConfig(
            parallel_fixers=parallel_fixers,
            max_parallel_fixers=max_parallel_fixers,
        ),
        max_review_cycles=3,
    )
    engine = OrchestratorEngine(config=config, dry_run=dry_run)
    engine.project_root = Path("/tmp/fake-project")
    engine.run_logger = None
    return engine


def _build_state() -> RunState:
    return RunState(
        run_id="test-run-001",
        feature_request="test feature",
        workflow_type=WorkflowType.FEATURE_DEVELOPMENT,
        workspace_dir="/tmp/ws",
        status=RunStatus.RUNNING,
        max_review_cycles=3,
    )


# ---------------------------------------------------------------------------
# Tests for _extract_issues_from_review
# ---------------------------------------------------------------------------

class TestExtractIssuesFromReview:
    """Test the static issue extraction / adaptation helper."""

    def test_empty_issues(self):
        result = OrchestratorEngine._extract_issues_from_review({"issues": []})
        assert result == []

    def test_no_issues_key(self):
        result = OrchestratorEngine._extract_issues_from_review({})
        assert result == []

    def test_dict_issues_get_file_path_attribute(self):
        review = _make_review_data(issues=[
            _make_issue("src/foo.py", "bug in foo"),
            _make_issue("src/bar.py", "bug in bar"),
        ])
        adapted = OrchestratorEngine._extract_issues_from_review(review)
        assert len(adapted) == 2
        assert adapted[0].file_path == "src/foo.py"
        assert adapted[1].file_path == "src/bar.py"
        # Also preserves original 'file' attr
        assert adapted[0].file == "src/foo.py"

    def test_dict_issue_with_none_file(self):
        review = _make_review_data(issues=[_make_issue(None)])
        adapted = OrchestratorEngine._extract_issues_from_review(review)
        assert len(adapted) == 1
        assert adapted[0].file_path is None

    def test_model_instance_issues(self):
        """When issues are already model instances (not dicts), still adapts."""
        issue_obj = SimpleNamespace(
            file="src/baz.py", severity="major",
            description="baz bug", line=5, suggestion=None,
        )
        review = {"issues": [issue_obj]}
        adapted = OrchestratorEngine._extract_issues_from_review(review)
        assert len(adapted) == 1
        assert adapted[0].file_path == "src/baz.py"


class TestExtractedIssuesCluster:
    """Verify that extracted issues cluster correctly."""

    def test_independent_files_produce_multiple_clusters(self):
        review = _make_review_data(issues=[
            _make_issue("src/a.py", "bug a"),
            _make_issue("src/b.py", "bug b"),
        ])
        adapted = OrchestratorEngine._extract_issues_from_review(review)
        clusters = cluster_issues(adapted)
        assert len(clusters) == 2

    def test_shared_file_produces_single_cluster(self):
        review = _make_review_data(issues=[
            _make_issue("src/a.py", "bug 1"),
            _make_issue("src/a.py", "bug 2"),
        ])
        adapted = OrchestratorEngine._extract_issues_from_review(review)
        clusters = cluster_issues(adapted)
        assert len(clusters) == 1

    def test_no_file_paths_produce_single_cluster(self):
        review = _make_review_data(issues=[
            _make_issue(None, "vague bug 1"),
            _make_issue(None, "vague bug 2"),
        ])
        adapted = OrchestratorEngine._extract_issues_from_review(review)
        clusters = cluster_issues(adapted)
        # All issues with None file_path → single cluster
        assert len(clusters) == 1


# ---------------------------------------------------------------------------
# Tests for _handle_review_cycle parallel dispatch
# ---------------------------------------------------------------------------

class TestHandleReviewCycleParallelDispatch:
    """Integration-style tests for the parallel path in _handle_review_cycle."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "artifacts").mkdir()
        return ws

    def _write_review(self, workspace: Path, review_data: dict) -> None:
        review_path = workspace / "artifacts" / "review.json"
        review_path.write_text(json.dumps(review_data))

    @pytest.mark.asyncio
    async def test_parallel_dispatch_called_with_multiple_clusters(self, workspace):
        """REQ-012 / AC-009: Multiple independent issues → parallel dispatch."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        # First cycle: rejected with 2 independent issues
        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py", "bug a"),
                _make_issue("src/b.py", "bug b"),
            ],
        )
        # After parallel fix, review approves
        review_approve = _make_review_data(verdict="approve")

        call_count = 0

        def _write_approve(*args, **kwargs):
            """After dispatch, write an approving review for next iteration."""
            nonlocal call_count
            call_count += 1
            self._write_review(workspace, review_approve)

        self._write_review(workspace, review_reject)

        mock_parallel_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=5.0,
            merge_warnings=[],
        )

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=mock_parallel_result,
        ) as mock_dispatch, patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ) as mock_run_phase, patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            # Make the reviewer write an approve after being called
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=1.0, input_tokens=100, output_tokens=50,
            )
            mock_invoke.side_effect = lambda **kw: _write_approve() or mock_invoke.return_value

            await engine._handle_review_cycle(state, workspace, "test feature")

            # dispatch_parallel_fixers should have been called
            mock_dispatch.assert_called_once()
            call_kwargs = mock_dispatch.call_args
            assert len(call_kwargs.kwargs["clusters"]) == 2
            assert call_kwargs.kwargs["config"] == engine.config.fixer

    @pytest.mark.asyncio
    async def test_cycle_counter_incremented_by_one(self, workspace):
        """Cycle counter incremented by exactly 1 per round."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py", "bug a"),
                _make_issue("src/b.py", "bug b"),
            ],
        )
        review_approve = _make_review_data(verdict="approve")

        self._write_review(workspace, review_reject)

        mock_parallel_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=2.0,
        )

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=mock_parallel_result,
        ), patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ), patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=0.5, input_tokens=50, output_tokens=25,
            )
            # After reviewer call, write an approve
            mock_invoke.side_effect = (
                lambda **kw: self._write_review(workspace, review_approve)
                or mock_invoke.return_value
            )

            assert state.review_cycles == 0
            await engine._handle_review_cycle(state, workspace, "test")
            assert state.review_cycles == 1  # exactly 1

    @pytest.mark.asyncio
    async def test_telemetry_recorded(self, workspace):
        """ParallelFixerRoundRecord is appended to state after parallel dispatch."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py"),
                _make_issue("src/b.py"),
            ],
        )
        review_approve = _make_review_data(verdict="approve")
        self._write_review(workspace, review_reject)

        mock_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0", "1"],
            agents_failed=[],
            total_cost_usd=4.0,
        )

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=mock_result,
        ), patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ), patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=0.5, input_tokens=50, output_tokens=25,
            )
            mock_invoke.side_effect = (
                lambda **kw: self._write_review(workspace, review_approve)
                or mock_invoke.return_value
            )

            await engine._handle_review_cycle(state, workspace, "test")

        assert len(state.parallel_fixer_rounds) == 1
        record = state.parallel_fixer_rounds[0]
        assert record.cycle_index == 1
        assert record.clusters_detected == 2
        assert record.agents_spawned == 2
        assert record.agents_succeeded == 2
        assert record.agents_failed == 0
        assert record.total_cost_usd == 4.0

    @pytest.mark.asyncio
    async def test_all_agents_failed_breaks_loop(self, workspace):
        """When all parallel agents fail, the loop stops with engineer failure."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py"),
                _make_issue("src/b.py"),
            ],
        )
        self._write_review(workspace, review_reject)

        mock_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=[],
            agents_failed=["0", "1"],
            total_cost_usd=3.0,
        )

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=mock_result,
        ), patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ) as mock_run_phase:
            await engine._handle_review_cycle(state, workspace, "test")

        # QA/reviewer should NOT have been invoked
        mock_run_phase.assert_not_called()
        assert state.phases["engineer"].status == PhaseStatus.FAILED


class TestHandleReviewCycleFallback:
    """Tests for the single-agent fallback path."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "artifacts").mkdir()
        return ws

    def _write_review(self, workspace: Path, review_data: dict) -> None:
        (workspace / "artifacts" / "review.json").write_text(json.dumps(review_data))

    @pytest.mark.asyncio
    async def test_single_cluster_falls_back_to_legacy(self, workspace):
        """REQ-005: Single cluster → legacy single-agent path."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        # Two issues in same file → 1 cluster → no parallel
        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py", "bug 1"),
                _make_issue("src/a.py", "bug 2"),
            ],
        )
        review_approve = _make_review_data(verdict="approve")
        self._write_review(workspace, review_reject)

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ), patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=1.0, input_tokens=100, output_tokens=50,
            )
            mock_invoke.side_effect = (
                lambda **kw: self._write_review(workspace, review_approve)
                or mock_invoke.return_value
            )

            await engine._handle_review_cycle(state, workspace, "test")

            # Parallel dispatch should NOT have been called
            mock_dispatch.assert_not_called()
            # Legacy invoke should have been called (engineer)
            assert mock_invoke.call_count >= 1

    @pytest.mark.asyncio
    async def test_parallel_disabled_falls_back(self, workspace):
        """When config.fixer.parallel_fixers=False, always use legacy path."""
        engine = _build_engine(parallel_fixers=False)
        state = _build_state()

        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py"),
                _make_issue("src/b.py"),
            ],
        )
        review_approve = _make_review_data(verdict="approve")
        self._write_review(workspace, review_reject)

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ), patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=1.0, input_tokens=100, output_tokens=50,
            )
            mock_invoke.side_effect = (
                lambda **kw: self._write_review(workspace, review_approve)
                or mock_invoke.return_value
            )

            await engine._handle_review_cycle(state, workspace, "test")
            mock_dispatch.assert_not_called()

    @pytest.mark.asyncio
    async def test_dry_run_skips_parallel(self, workspace):
        """dry_run mode never dispatches parallel fixers."""
        engine = _build_engine(parallel_fixers=True, dry_run=True)
        state = _build_state()

        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py"),
                _make_issue("src/b.py"),
            ],
        )
        review_approve = _make_review_data(verdict="approve")
        self._write_review(workspace, review_reject)

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ):
            # Write approve so QA/reviewer reads it next iteration
            self._write_review(workspace, review_approve)
            await engine._handle_review_cycle(state, workspace, "test")
            mock_dispatch.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_issues_falls_back(self, workspace):
        """Review with no issues list → empty clusters → falls back to legacy."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        review_reject = _make_review_data(verdict="reject", issues=[])
        review_approve = _make_review_data(verdict="approve")
        self._write_review(workspace, review_reject)

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
        ) as mock_dispatch, patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ), patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=1.0, input_tokens=100, output_tokens=50,
            )
            mock_invoke.side_effect = (
                lambda **kw: self._write_review(workspace, review_approve)
                or mock_invoke.return_value
            )

            await engine._handle_review_cycle(state, workspace, "test")
            mock_dispatch.assert_not_called()


class TestHandleReviewCycleMergeWarnings:
    """Test merge warning handling."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        ws = tmp_path / "workspace"
        ws.mkdir()
        (ws / "artifacts").mkdir()
        return ws

    @pytest.mark.asyncio
    async def test_merge_warnings_logged(self, workspace):
        """Merge warnings are logged but don't prevent continuation."""
        engine = _build_engine(parallel_fixers=True)
        state = _build_state()

        review_reject = _make_review_data(
            verdict="reject",
            issues=[
                _make_issue("src/a.py"),
                _make_issue("src/b.py"),
            ],
        )
        review_approve = _make_review_data(verdict="approve")
        (workspace / "artifacts" / "review.json").write_text(json.dumps(review_reject))

        mock_result = ParallelFixerResult(
            clusters_dispatched=2,
            agents_succeeded=["0"],
            agents_failed=["1"],
            total_cost_usd=3.0,
            merge_warnings=["Conflict in cluster 1"],
        )

        with patch(
            "orchestrator.engine.dispatch_parallel_fixers",
            new_callable=AsyncMock,
            return_value=mock_result,
        ), patch.object(
            engine, "_run_phase", new_callable=AsyncMock,
        ), patch.object(
            engine, "_invoke_with_retry", new_callable=AsyncMock,
        ) as mock_invoke:
            mock_invoke.return_value = MagicMock(
                success=True, cost_usd=0.5, input_tokens=50, output_tokens=25,
            )
            mock_invoke.side_effect = (
                lambda **kw: (workspace / "artifacts" / "review.json").write_text(
                    json.dumps(review_approve)
                )
                or mock_invoke.return_value
            )

            await engine._handle_review_cycle(state, workspace, "test")

        # Even with merge warning, QA ran (1 agent succeeded)
        assert len(state.parallel_fixer_rounds) == 1
        assert state.parallel_fixer_rounds[0].agents_succeeded == 1
        assert state.parallel_fixer_rounds[0].agents_failed == 1
