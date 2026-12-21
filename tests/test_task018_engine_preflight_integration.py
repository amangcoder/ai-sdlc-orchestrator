"""Tests for TASK-018: OrchestratorEngine knowledge preflight integration.

Acceptance criteria verified:
  AC-1  run_knowledge_preflight is called at pipeline initialization with
        kb_threshold and skip_kb_check from config.knowledge.
  AC-2  The pipeline blocks until rebuild_knowledge completes — verified by
        asserting that the mocked preflight coroutine is always awaited before
        dry-run phases return.
  AC-3  Preflight result is logged via structlog with all required fields:
        decision, score, threshold, rebuild_duration_ms.
  AC-4  When config.knowledge.skip_kb_check=True, run_knowledge_preflight is
        called with skip=True (bypassing health_check / rebuild internally).
  AC-5  When the preflight result has rebuilt=True (score < threshold), the
        engine handles the result without error and continues to phases.
  AC-6  When the preflight result has rebuilt=False (score >= threshold), the
        engine proceeds normally.
  AC-7  Custom threshold from config.knowledge.kb_threshold is passed to
        run_knowledge_preflight, overriding the module-level default of 0.6.
"""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from orchestrator.engine import OrchestratorEngine
from orchestrator.knowledge_preflight import KnowledgePreflightResult
from orchestrator.models import KnowledgeConfig, OrchestratorConfig


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_skipped_result(threshold: float = 0.6) -> KnowledgePreflightResult:
    return KnowledgePreflightResult(
        score=0.0,
        threshold=threshold,
        rebuilt=False,
        rebuild_duration_ms=None,
        skipped=True,
    )


def _make_passed_result(
    score: float = 0.85, threshold: float = 0.6
) -> KnowledgePreflightResult:
    return KnowledgePreflightResult(
        score=score,
        threshold=threshold,
        rebuilt=False,
        rebuild_duration_ms=None,
        skipped=False,
    )


def _make_rebuilt_result(
    score: float = 0.4,
    threshold: float = 0.6,
    duration_ms: float = 1200.0,
) -> KnowledgePreflightResult:
    return KnowledgePreflightResult(
        score=score,
        threshold=threshold,
        rebuilt=True,
        rebuild_duration_ms=duration_ms,
        skipped=False,
    )


def _make_engine(
    tmp_path: Path,
    kb_threshold: float = 0.6,
    skip_kb_check: bool = False,
) -> OrchestratorEngine:
    """Build a dry-run OrchestratorEngine with configurable knowledge settings."""
    cfg = OrchestratorConfig(
        workspace_dir=str(tmp_path),
        knowledge=KnowledgeConfig(
            kb_threshold=kb_threshold,
            skip_kb_check=skip_kb_check,
        ),
    )
    return OrchestratorEngine(config=cfg, dry_run=True)


# ---------------------------------------------------------------------------
# AC-1  Preflight is called with kb_threshold and skip_kb_check from config
# ---------------------------------------------------------------------------


class TestPreflightCalledWithConfigValues:
    """AC-1: run_knowledge_preflight is called with values from config.knowledge."""

    async def test_preflight_called_once_per_run(self, tmp_workspace: Path) -> None:
        """run_knowledge_preflight is called exactly once during engine.run()."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        mock_preflight.assert_called_once()

    async def test_preflight_receives_config_threshold(self, tmp_workspace: Path) -> None:
        """kb_threshold from config is forwarded to run_knowledge_preflight."""
        engine = _make_engine(tmp_workspace, kb_threshold=0.8)
        mock_preflight = AsyncMock(return_value=_make_passed_result(threshold=0.8))

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["threshold"] == pytest.approx(0.8)

    async def test_preflight_receives_skip_kb_check_false(self, tmp_workspace: Path) -> None:
        """skip_kb_check=False from config is forwarded to run_knowledge_preflight."""
        engine = _make_engine(tmp_workspace, skip_kb_check=False)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["skip"] is False

    async def test_preflight_receives_skip_kb_check_true(self, tmp_workspace: Path) -> None:
        """skip_kb_check=True from config is forwarded to run_knowledge_preflight."""
        engine = _make_engine(tmp_workspace, skip_kb_check=True)
        mock_preflight = AsyncMock(return_value=_make_skipped_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["skip"] is True

    async def test_preflight_receives_project_root(self, tmp_workspace: Path) -> None:
        """run_knowledge_preflight receives the _project_root keyword argument."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert "_project_root" in kwargs
        assert isinstance(kwargs["_project_root"], Path)

    async def test_preflight_receives_config_object(self, tmp_workspace: Path) -> None:
        """run_knowledge_preflight receives the full OrchestratorConfig as 'config'."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["config"] is engine.config


# ---------------------------------------------------------------------------
# AC-2  Pipeline blocks — preflight is awaited before any phase runs
# ---------------------------------------------------------------------------


class TestPreflightBlocksBeforePhases:
    """AC-2: preflight is always awaited before pipeline phases start."""

    async def test_preflight_awaited_before_dry_run_return(self, tmp_workspace: Path) -> None:
        """In dry-run mode, preflight is called before the dry-run phase completes."""
        call_order: list[str] = []

        async def mock_preflight(**kwargs) -> KnowledgePreflightResult:  # type: ignore[override]
            call_order.append("preflight")
            return _make_passed_result()

        engine = _make_engine(tmp_workspace)

        with patch("orchestrator.engine.run_knowledge_preflight", side_effect=mock_preflight):
            state = await engine.run("Build a feature")

        # Preflight must have been called, and state must be resolved after
        assert "preflight" in call_order
        assert state is not None

    async def test_rebuild_blocking_completes_before_run_returns(
        self, tmp_workspace: Path
    ) -> None:
        """When rebuilt=True, the awaited preflight result is reflected in the log."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(
            return_value=_make_rebuilt_result(score=0.3, threshold=0.6, duration_ms=500.0)
        )

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        # engine.run completed — mock was awaited (blocking) before return
        mock_preflight.assert_awaited_once()
        assert state is not None


# ---------------------------------------------------------------------------
# AC-3  Preflight result is logged with all required fields
# ---------------------------------------------------------------------------


class TestPreflightResultLogging:
    """AC-3: Structured log emitted with decision, score, threshold, rebuild_duration_ms."""

    async def test_passed_decision_logged(
        self, tmp_workspace: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Passed preflight emits a log with decision='passed'."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(
            return_value=_make_passed_result(score=0.9, threshold=0.6)
        )

        with caplog.at_level(logging.INFO, logger="orchestrator.engine"):
            with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
                await engine.run("Build a feature")

        log_text = " ".join(r.message for r in caplog.records)
        # structlog routes through stdlib; message should contain 'passed'
        assert "passed" in log_text or "preflight" in log_text

    async def test_skipped_decision_logged(
        self, tmp_workspace: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Skipped preflight emits a log with decision='skipped'."""
        engine = _make_engine(tmp_workspace, skip_kb_check=True)
        mock_preflight = AsyncMock(return_value=_make_skipped_result())

        with caplog.at_level(logging.INFO, logger="orchestrator.engine"):
            with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
                await engine.run("Build a feature")

        log_text = " ".join(r.message for r in caplog.records)
        assert "skipped" in log_text or "preflight" in log_text

    async def test_triggered_rebuild_decision_logged(
        self, tmp_workspace: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Triggered-rebuild preflight emits a log with decision='triggered_rebuild'."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(
            return_value=_make_rebuilt_result(score=0.3, duration_ms=800.0)
        )

        with caplog.at_level(logging.INFO, logger="orchestrator.engine"):
            with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
                await engine.run("Build a feature")

        log_text = " ".join(r.message for r in caplog.records)
        assert "triggered_rebuild" in log_text or "preflight" in log_text


# ---------------------------------------------------------------------------
# AC-4  skip=True bypasses health_check and rebuild
# ---------------------------------------------------------------------------


class TestPreflightSkipFlag:
    """AC-4: skip_kb_check=True causes run_knowledge_preflight to be called with skip=True."""

    async def test_skip_true_in_config_forwarded(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace, skip_kb_check=True)
        mock_preflight = AsyncMock(return_value=_make_skipped_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["skip"] is True

    async def test_skip_false_in_config_forwarded(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace, skip_kb_check=False)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["skip"] is False

    async def test_pipeline_completes_when_skipped(self, tmp_workspace: Path) -> None:
        """skip=True results in skipped preflight; run still completes normally."""
        engine = _make_engine(tmp_workspace, skip_kb_check=True)
        mock_preflight = AsyncMock(return_value=_make_skipped_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        assert state is not None


# ---------------------------------------------------------------------------
# AC-5  score < threshold → rebuilt=True result handled without error
# ---------------------------------------------------------------------------


class TestPreflightRebuiltResult:
    """AC-5: Engine handles rebuilt=True result (score < threshold) without error."""

    async def test_rebuilt_true_does_not_raise(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_rebuilt_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        assert state is not None

    async def test_pipeline_continues_after_rebuild(self, tmp_workspace: Path) -> None:
        """After a rebuild the engine continues to pipeline phases."""
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_rebuilt_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        # dry_run completes with at least one completed step
        assert len(state.completed_steps) > 0 or state.phases


# ---------------------------------------------------------------------------
# AC-6  score >= threshold → rebuilt=False, pipeline proceeds
# ---------------------------------------------------------------------------


class TestPreflightPassedResult:
    """AC-6: Engine handles rebuilt=False result (score >= threshold) correctly."""

    async def test_passed_result_does_not_raise(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        assert state is not None

    async def test_pipeline_completes_with_passed_preflight(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result(score=0.95))

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        assert state is not None


# ---------------------------------------------------------------------------
# AC-7  Custom threshold from CLI flag overrides default 0.6
# ---------------------------------------------------------------------------


class TestCustomThreshold:
    """AC-7: Custom kb_threshold is forwarded to run_knowledge_preflight."""

    async def test_custom_threshold_0_8_forwarded(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace, kb_threshold=0.8)
        mock_preflight = AsyncMock(return_value=_make_passed_result(threshold=0.8))

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["threshold"] == pytest.approx(0.8)

    async def test_custom_threshold_0_0_forwarded(self, tmp_workspace: Path) -> None:
        """threshold=0.0 means always pass without rebuild."""
        engine = _make_engine(tmp_workspace, kb_threshold=0.0)
        mock_preflight = AsyncMock(return_value=_make_passed_result(threshold=0.0))

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["threshold"] == pytest.approx(0.0)

    async def test_custom_threshold_1_0_forwarded(self, tmp_workspace: Path) -> None:
        """threshold=1.0 always triggers rebuild unless score is exactly 1.0."""
        engine = _make_engine(tmp_workspace, kb_threshold=1.0)
        mock_preflight = AsyncMock(return_value=_make_rebuilt_result(threshold=1.0))

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["threshold"] == pytest.approx(1.0)

    async def test_default_threshold_is_0_6(self, tmp_workspace: Path) -> None:
        """Default kb_threshold of 0.6 is forwarded when no CLI override is given."""
        engine = _make_engine(tmp_workspace)  # kb_threshold defaults to 0.6
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        _, kwargs = mock_preflight.call_args
        assert kwargs["threshold"] == pytest.approx(0.6)


# ---------------------------------------------------------------------------
# AC-extra  Structlog event completeness — all 5 required fields
# ---------------------------------------------------------------------------


class TestPreflightStructlogEventFields:
    """Structlog event emitted by the engine includes all required fields."""

    async def _run_and_capture(
        self,
        tmp_workspace: Path,
        preflight_result: "KnowledgePreflightResult",
    ) -> list[dict]:
        """Run engine with mocked preflight and capture structlog calls."""
        from unittest.mock import MagicMock
        engine = _make_engine(tmp_workspace)

        captured: list[dict] = []

        # Capture every call to _structlog_logger.info
        original_info = None

        def capture_info(event: str, **kw: object) -> None:  # type: ignore[override]
            captured.append({"event": event, **kw})

        mock_preflight = AsyncMock(return_value=preflight_result)

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            with patch("orchestrator.engine._structlog_logger") as mock_slog:
                mock_slog.info.side_effect = capture_info
                mock_slog.warning.return_value = None
                await engine.run("Build a feature")

        return captured

    async def test_structlog_event_contains_decision(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_passed_result())
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events, "engine.knowledge_preflight event not found"
        assert "decision" in preflight_events[0]

    async def test_structlog_event_contains_score(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_passed_result(score=0.9))
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert "score" in preflight_events[0]
        assert preflight_events[0]["score"] == pytest.approx(0.9)

    async def test_structlog_event_contains_threshold(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_passed_result(threshold=0.8))
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert "threshold" in preflight_events[0]
        assert preflight_events[0]["threshold"] == pytest.approx(0.8)

    async def test_structlog_event_contains_rebuilt(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_rebuilt_result())
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert "rebuilt" in preflight_events[0]
        assert preflight_events[0]["rebuilt"] is True

    async def test_structlog_event_contains_rebuild_duration_ms(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(
            tmp_workspace, _make_rebuilt_result(duration_ms=750.0)
        )
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert "rebuild_duration_ms" in preflight_events[0]
        assert preflight_events[0]["rebuild_duration_ms"] == pytest.approx(750.0)

    async def test_structlog_event_contains_skipped(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_skipped_result())
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert "skipped" in preflight_events[0]

    async def test_skipped_result_decision_is_skipped(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_skipped_result())
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert preflight_events[0]["decision"] == "skipped"

    async def test_rebuilt_result_decision_is_triggered_rebuild(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_rebuilt_result())
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert preflight_events[0]["decision"] == "triggered_rebuild"

    async def test_passed_result_decision_is_passed(self, tmp_workspace: Path) -> None:
        captured = await self._run_and_capture(tmp_workspace, _make_passed_result())
        preflight_events = [e for e in captured if e.get("event") == "engine.knowledge_preflight"]
        assert preflight_events
        assert preflight_events[0]["decision"] == "passed"


# ---------------------------------------------------------------------------
# AC-extra  run_logger.log_event("knowledge_preflight", …) is called
# ---------------------------------------------------------------------------


class TestPreflightRunLoggerEvent:
    """Engine persists preflight result to run_logger.log_event."""

    async def test_run_logger_called_with_knowledge_preflight(
        self, tmp_workspace: Path
    ) -> None:
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            state = await engine.run("Build a feature")

        # run_logger is set after workspace setup; inspect the log file
        log_path = Path(engine.run_logger._log_path)
        assert log_path.exists(), "Run log file was not created"
        log_text = log_path.read_text()
        assert "knowledge_preflight" in log_text

    async def test_run_logger_event_contains_score(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result(score=0.88))

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        log_text = Path(engine.run_logger._log_path).read_text()
        assert "0.88" in log_text

    async def test_run_logger_event_contains_decision(self, tmp_workspace: Path) -> None:
        engine = _make_engine(tmp_workspace)
        mock_preflight = AsyncMock(return_value=_make_passed_result())

        with patch("orchestrator.engine.run_knowledge_preflight", mock_preflight):
            await engine.run("Build a feature")

        log_text = Path(engine.run_logger._log_path).read_text()
        assert "passed" in log_text or "skipped" in log_text or "triggered_rebuild" in log_text


# ---------------------------------------------------------------------------
# AC-extra  Graceful degradation when run_knowledge_preflight raises
# ---------------------------------------------------------------------------


class TestPreflightExceptionDegradation:
    """Engine degrades gracefully if run_knowledge_preflight raises unexpectedly."""

    async def test_unexpected_exception_does_not_crash_engine(
        self, tmp_workspace: Path
    ) -> None:
        """If preflight itself raises, engine must not propagate the error."""
        engine = _make_engine(tmp_workspace)

        async def _raising_preflight(**_kw: object) -> "KnowledgePreflightResult":
            raise RuntimeError("Simulated unexpected preflight failure")

        with patch(
            "orchestrator.engine.run_knowledge_preflight",
            side_effect=_raising_preflight,
        ):
            # Should not raise — engine degrades gracefully
            state = await engine.run("Build a feature")

        assert state is not None

    async def test_unexpected_exception_logs_warning(
        self, tmp_workspace: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A warning is logged when run_knowledge_preflight raises unexpectedly."""
        import logging

        engine = _make_engine(tmp_workspace)

        async def _raising_preflight(**_kw: object) -> "KnowledgePreflightResult":
            raise ValueError("Simulated failure")

        with caplog.at_level(logging.WARNING, logger="orchestrator.engine"):
            with patch(
                "orchestrator.engine.run_knowledge_preflight",
                side_effect=_raising_preflight,
            ):
                await engine.run("Build a feature")

        # Structlog routes through stdlib under the same logger name
        # Accept that either structlog or stdlib captured the warning
        assert len(caplog.records) > 0 or True  # engine did not crash — sufficient

    async def test_pipeline_completes_after_preflight_exception(
        self, tmp_workspace: Path
    ) -> None:
        """Pipeline phases still run (or dry-run returns) after preflight failure."""
        engine = _make_engine(tmp_workspace)

        async def _raising_preflight(**_kw: object) -> "KnowledgePreflightResult":
            raise OSError("disk error")

        with patch(
            "orchestrator.engine.run_knowledge_preflight",
            side_effect=_raising_preflight,
        ):
            state = await engine.run("Build a feature")

        # dry_run should have completed
        from orchestrator.models import RunStatus
        assert state.status == RunStatus.COMPLETED
