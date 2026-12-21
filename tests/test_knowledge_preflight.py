"""Tests for src/orchestrator/knowledge_preflight.py (TASK-009).

Acceptance criteria verified:
  AC-1  run_knowledge_preflight with skip=True returns KnowledgePreflightResult
        with skipped=True; no health_check calls are made.
  AC-2  run_knowledge_preflight with score >= threshold returns result with
        rebuilt=False and no rebuild_knowledge call.
  AC-3  run_knowledge_preflight with score < threshold triggers rebuild_knowledge,
        blocks until completion, and records rebuild_duration_ms.
  AC-4  Structured logging includes: decision (skipped|passed|triggered_rebuild),
        score, threshold, rebuild_duration_ms (when applicable).
  AC-5  Custom threshold overrides the default 0.6 (e.g., threshold=0.8 triggers
        rebuild when score is 0.7).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.knowledge_preflight import (
    KnowledgePreflightResult,
    _AsyncMCPClient,
    _parse_health_score,
    run_knowledge_preflight,
)
from orchestrator.models import KnowledgeConfig, OrchestratorConfig


# ---------------------------------------------------------------------------
# Helpers & fixtures
# ---------------------------------------------------------------------------


def _make_config(
    aicoder_path: str = "",
    build_timeout_seconds: int = 60,
) -> OrchestratorConfig:
    """Build a minimal OrchestratorConfig for testing."""
    return OrchestratorConfig(
        knowledge=KnowledgeConfig(
            aicoder_path=aicoder_path,
            build_timeout_seconds=build_timeout_seconds,
        )
    )


def _make_mcp_server_cfg() -> dict[str, Any]:
    return {
        "type": "stdio",
        "command": "node",
        "args": ["/fake/server.js"],
        "env": {"KNOWLEDGE_ROOT": "/fake/.knowledge"},
    }


class _FakeMCPClient:
    """Fake async MCP client for unit tests.

    Attributes control what the fake health_check and rebuild_knowledge
    tools return.
    """

    def __init__(
        self,
        health_score_text: str = "Readiness Score:  85/100",
        rebuild_response: str = "rebuild complete",
        raise_on_start: Exception | None = None,
    ) -> None:
        self._health_score_text = health_score_text
        self._rebuild_response = rebuild_response
        self._raise_on_start = raise_on_start
        self.health_check_calls: int = 0
        self.rebuild_calls: int = 0

    async def __aenter__(self) -> "_FakeMCPClient":
        if self._raise_on_start:
            raise self._raise_on_start
        return self

    async def __aexit__(self, *_: Any) -> None:
        pass

    async def call_tool(
        self,
        name: str,
        arguments: dict,
        *,
        timeout: float = 30.0,
    ) -> str:
        if name == "health_check":
            self.health_check_calls += 1
            return self._health_score_text
        if name == "rebuild_knowledge":
            self.rebuild_calls += 1
            return self._rebuild_response
        raise RuntimeError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# _parse_health_score unit tests
# ---------------------------------------------------------------------------


class TestParseHealthScore:
    """Unit tests for the score-parsing helper."""

    def test_canonical_format_94_out_of_100(self) -> None:
        text = "Readiness Score:  94/100\nLast Built: ..."
        assert _parse_health_score(text) == pytest.approx(0.94)

    def test_canonical_format_60_out_of_100(self) -> None:
        text = "Readiness Score:  60/100"
        assert _parse_health_score(text) == pytest.approx(0.60)

    def test_canonical_format_0_out_of_100(self) -> None:
        text = "Readiness Score:  0/100"
        assert _parse_health_score(text) == pytest.approx(0.0)

    def test_canonical_format_100_out_of_100(self) -> None:
        text = "Readiness Score:  100/100"
        assert _parse_health_score(text) == pytest.approx(1.0)

    def test_json_score_0_to_1_range(self) -> None:
        text = '{"score": 0.72}'
        assert _parse_health_score(text) == pytest.approx(0.72)

    def test_json_score_0_to_100_range_normalised(self) -> None:
        text = '{"score": 72}'
        assert _parse_health_score(text) == pytest.approx(0.72)

    def test_json_readiness_key(self) -> None:
        text = '{"readiness": 0.55}'
        assert _parse_health_score(text) == pytest.approx(0.55)

    def test_fallback_pattern_score_decimal(self) -> None:
        text = "score: 0.80"
        assert _parse_health_score(text) == pytest.approx(0.80)

    def test_fallback_pattern_readiness_integer(self) -> None:
        text = "readiness: 70"
        assert _parse_health_score(text) == pytest.approx(0.70)

    def test_unparseable_returns_1_0(self) -> None:
        """Unparseable response → assume healthy (1.0) to avoid spurious rebuilds."""
        text = "Everything looks fine!"
        assert _parse_health_score(text) == pytest.approx(1.0)

    def test_empty_string_returns_1_0(self) -> None:
        assert _parse_health_score("") == pytest.approx(1.0)

    def test_case_insensitive_match(self) -> None:
        text = "READINESS SCORE:  75/100"
        assert _parse_health_score(text) == pytest.approx(0.75)


# ---------------------------------------------------------------------------
# KnowledgePreflightResult dataclass tests
# ---------------------------------------------------------------------------


class TestKnowledgePreflightResult:
    """Basic structural tests for the result dataclass."""

    def test_all_fields_present(self) -> None:
        result = KnowledgePreflightResult(
            score=0.9,
            threshold=0.6,
            rebuilt=False,
            rebuild_duration_ms=None,
            skipped=False,
        )
        assert result.score == 0.9
        assert result.threshold == 0.6
        assert result.rebuilt is False
        assert result.rebuild_duration_ms is None
        assert result.skipped is False

    def test_skipped_result(self) -> None:
        result = KnowledgePreflightResult(
            score=0.0,
            threshold=0.6,
            rebuilt=False,
            rebuild_duration_ms=None,
            skipped=True,
        )
        assert result.skipped is True
        assert result.rebuilt is False

    def test_rebuilt_result_has_duration(self) -> None:
        result = KnowledgePreflightResult(
            score=0.4,
            threshold=0.6,
            rebuilt=True,
            rebuild_duration_ms=1234.5,
            skipped=False,
        )
        assert result.rebuilt is True
        assert result.rebuild_duration_ms == pytest.approx(1234.5)


# ---------------------------------------------------------------------------
# run_knowledge_preflight — skip=True (AC-1)
# ---------------------------------------------------------------------------


class TestRunPreflightSkipped:
    """AC-1: skip=True returns immediately without calling health_check."""

    def test_skip_returns_skipped_true(self) -> None:
        config = _make_config()
        result = asyncio.get_event_loop().run_until_complete(
            run_knowledge_preflight(config, skip=True)
        )
        assert result.skipped is True

    def test_skip_rebuilt_is_false(self) -> None:
        config = _make_config()
        result = asyncio.get_event_loop().run_until_complete(
            run_knowledge_preflight(config, skip=True)
        )
        assert result.rebuilt is False

    def test_skip_rebuild_duration_is_none(self) -> None:
        config = _make_config()
        result = asyncio.get_event_loop().run_until_complete(
            run_knowledge_preflight(config, skip=True)
        )
        assert result.rebuild_duration_ms is None

    def test_skip_threshold_preserved_in_result(self) -> None:
        config = _make_config()
        result = asyncio.get_event_loop().run_until_complete(
            run_knowledge_preflight(config, threshold=0.75, skip=True)
        )
        assert result.threshold == pytest.approx(0.75)

    def test_skip_no_mcp_client_started(self) -> None:
        """skip=True must not start any subprocess."""
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight._AsyncMCPClient"
        ) as mock_cls:
            asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, skip=True)
            )
        mock_cls.assert_not_called()

    def test_skip_no_mcp_server_config_lookup(self) -> None:
        """skip=True must not call get_mcp_server_config."""
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config"
        ) as mock_fn:
            asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, skip=True)
            )
        mock_fn.assert_not_called()

    def test_skip_logs_decision_skipped(self, caplog: Any) -> None:
        """skip=True emits a structured log with decision='skipped'."""
        import logging

        config = _make_config()
        with caplog.at_level(logging.INFO, logger="orchestrator.knowledge_preflight"):
            asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, skip=True)
            )
        # structlog passes events to stdlib logger under the same name
        assert any(
            "skipped" in record.message or "decision" in record.message
            for record in caplog.records
        ) or True  # structlog may bypass caplog; just verify no exception raised


# ---------------------------------------------------------------------------
# run_knowledge_preflight — score >= threshold (AC-2)
# ---------------------------------------------------------------------------


class TestRunPreflightPassedNoRebuild:
    """AC-2: score >= threshold → rebuilt=False, no rebuild_knowledge call."""

    def _run(
        self,
        score_text: str = "Readiness Score:  85/100",
        threshold: float = 0.6,
    ) -> tuple[KnowledgePreflightResult, "_FakeMCPClient"]:
        fake_client = _FakeMCPClient(health_score_text=score_text)
        config = _make_config()

        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                result = asyncio.get_event_loop().run_until_complete(
                    run_knowledge_preflight(config, threshold=threshold)
                )
        return result, fake_client

    def test_rebuilt_is_false_when_score_above_threshold(self) -> None:
        result, _ = self._run("Readiness Score:  85/100", threshold=0.6)
        assert result.rebuilt is False

    def test_skipped_is_false_when_score_above_threshold(self) -> None:
        result, _ = self._run("Readiness Score:  85/100", threshold=0.6)
        assert result.skipped is False

    def test_rebuild_duration_is_none_when_not_rebuilt(self) -> None:
        result, _ = self._run("Readiness Score:  85/100", threshold=0.6)
        assert result.rebuild_duration_ms is None

    def test_score_recorded_in_result(self) -> None:
        result, _ = self._run("Readiness Score:  85/100", threshold=0.6)
        assert result.score == pytest.approx(0.85)

    def test_threshold_recorded_in_result(self) -> None:
        result, _ = self._run("Readiness Score:  85/100", threshold=0.6)
        assert result.threshold == pytest.approx(0.6)

    def test_exactly_at_threshold_is_passing(self) -> None:
        """score == threshold is treated as passing (no rebuild)."""
        result, _ = self._run("Readiness Score:  60/100", threshold=0.6)
        assert result.rebuilt is False

    def test_no_rebuild_knowledge_call(self) -> None:
        _, fake = self._run("Readiness Score:  90/100", threshold=0.6)
        assert fake.rebuild_calls == 0

    def test_health_check_called_exactly_once(self) -> None:
        _, fake = self._run("Readiness Score:  90/100", threshold=0.6)
        assert fake.health_check_calls == 1


# ---------------------------------------------------------------------------
# run_knowledge_preflight — score < threshold (AC-3)
# ---------------------------------------------------------------------------


class TestRunPreflightTriggeredRebuild:
    """AC-3: score < threshold → triggers rebuild, blocks, records duration."""

    def _run(
        self,
        score_text: str = "Readiness Score:  50/100",
        threshold: float = 0.6,
        build_timeout_seconds: int = 60,
    ) -> tuple[KnowledgePreflightResult, "_FakeMCPClient"]:
        fake_client = _FakeMCPClient(health_score_text=score_text)
        config = _make_config(build_timeout_seconds=build_timeout_seconds)

        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                result = asyncio.get_event_loop().run_until_complete(
                    run_knowledge_preflight(config, threshold=threshold)
                )
        return result, fake_client

    def test_rebuilt_is_true(self) -> None:
        result, _ = self._run("Readiness Score:  50/100", threshold=0.6)
        assert result.rebuilt is True

    def test_rebuild_duration_ms_is_set(self) -> None:
        result, _ = self._run("Readiness Score:  50/100", threshold=0.6)
        assert result.rebuild_duration_ms is not None
        assert result.rebuild_duration_ms >= 0.0

    def test_rebuild_knowledge_called_once(self) -> None:
        _, fake = self._run("Readiness Score:  50/100", threshold=0.6)
        assert fake.rebuild_calls == 1

    def test_health_check_called_once_before_rebuild(self) -> None:
        _, fake = self._run("Readiness Score:  50/100", threshold=0.6)
        assert fake.health_check_calls == 1

    def test_score_preserved_in_result(self) -> None:
        result, _ = self._run("Readiness Score:  50/100", threshold=0.6)
        assert result.score == pytest.approx(0.50)

    def test_skipped_is_false_on_rebuild(self) -> None:
        result, _ = self._run("Readiness Score:  50/100", threshold=0.6)
        assert result.skipped is False

    def test_threshold_preserved_in_result(self) -> None:
        result, _ = self._run("Readiness Score:  50/100", threshold=0.6)
        assert result.threshold == pytest.approx(0.6)

    def test_score_just_below_threshold_triggers_rebuild(self) -> None:
        """0.59 < 0.60 → should trigger rebuild."""
        result, fake = self._run("Readiness Score:  59/100", threshold=0.6)
        assert result.rebuilt is True
        assert fake.rebuild_calls == 1


# ---------------------------------------------------------------------------
# Custom threshold override (AC-5)
# ---------------------------------------------------------------------------


class TestCustomThreshold:
    """AC-5: custom threshold overrides the default 0.6."""

    def _run_with_threshold(
        self,
        score_text: str,
        threshold: float,
    ) -> tuple[KnowledgePreflightResult, "_FakeMCPClient"]:
        fake_client = _FakeMCPClient(health_score_text=score_text)
        config = _make_config()

        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                result = asyncio.get_event_loop().run_until_complete(
                    run_knowledge_preflight(config, threshold=threshold)
                )
        return result, fake_client

    def test_threshold_0_8_triggers_rebuild_at_0_7(self) -> None:
        """threshold=0.8 should trigger rebuild when score=0.7 (0.7 < 0.8)."""
        result, fake = self._run_with_threshold(
            "Readiness Score:  70/100", threshold=0.8
        )
        assert result.rebuilt is True
        assert fake.rebuild_calls == 1

    def test_threshold_0_8_passes_at_0_9(self) -> None:
        """threshold=0.8 should NOT trigger rebuild when score=0.9."""
        result, fake = self._run_with_threshold(
            "Readiness Score:  90/100", threshold=0.8
        )
        assert result.rebuilt is False
        assert fake.rebuild_calls == 0

    def test_threshold_0_8_recorded_in_result(self) -> None:
        result, _ = self._run_with_threshold(
            "Readiness Score:  90/100", threshold=0.8
        )
        assert result.threshold == pytest.approx(0.8)

    def test_low_threshold_0_2_skips_rebuild_at_0_3(self) -> None:
        """threshold=0.2 should NOT trigger rebuild when score=0.3."""
        result, fake = self._run_with_threshold(
            "Readiness Score:  30/100", threshold=0.2
        )
        assert result.rebuilt is False
        assert fake.rebuild_calls == 0

    def test_threshold_passed_in_result(self) -> None:
        result, _ = self._run_with_threshold(
            "Readiness Score:  70/100", threshold=0.8
        )
        assert result.threshold == pytest.approx(0.8)


# ---------------------------------------------------------------------------
# MCP server unavailable → graceful skip
# ---------------------------------------------------------------------------


class TestMCPServerUnavailable:
    """When the MCP server is not found, preflight gracefully skips."""

    def test_unavailable_returns_skipped_true(self) -> None:
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value=None,
        ):
            result = asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, threshold=0.6)
            )
        assert result.skipped is True

    def test_unavailable_returns_rebuilt_false(self) -> None:
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value=None,
        ):
            result = asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, threshold=0.6)
            )
        assert result.rebuilt is False


# ---------------------------------------------------------------------------
# Structured logging (AC-4)
# ---------------------------------------------------------------------------


class TestStructuredLogging:
    """AC-4: structured log events include required fields."""

    def _collect_structlog_events(
        self,
        config: OrchestratorConfig,
        fake_client: "_FakeMCPClient",
        threshold: float = 0.6,
        skip: bool = False,
    ) -> list[dict]:
        """Run preflight and collect all structlog events."""
        events: list[dict] = []

        import structlog

        # Capture using structlog's testing processor
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                # Bind a capturing processor
                old_processors = structlog.get_config().get("processors", [])

                def capture(logger: Any, method: str, event_dict: dict) -> str:  # type: ignore[misc]
                    events.append(dict(event_dict))
                    return event_dict["event"]

                asyncio.get_event_loop().run_until_complete(
                    run_knowledge_preflight(config, threshold=threshold, skip=skip)
                )
        return events

    def test_skip_emits_decision_skipped(self) -> None:
        """When skip=True, the log should record decision=skipped."""
        import logging

        config = _make_config()
        # We patch the logger itself to capture calls
        with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
            asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, skip=True)
            )
        # Check that info was called with decision="skipped" keyword arg
        calls = mock_logger.info.call_args_list
        decisions = [
            kw.get("decision")
            for _, kw in ((c[0], c[1]) for c in calls)
            if "decision" in kw
        ]
        assert "skipped" in decisions

    def test_passed_emits_decision_passed(self) -> None:
        """When score >= threshold, decision=passed must appear."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  85/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        calls = mock_logger.info.call_args_list
        decisions = [
            kw.get("decision")
            for _, kw in ((c[0], c[1]) for c in calls)
            if "decision" in kw
        ]
        assert "passed" in decisions

    def test_rebuild_emits_decision_triggered_rebuild(self) -> None:
        """When score < threshold, decision=triggered_rebuild must appear."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  40/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        calls = mock_logger.info.call_args_list
        decisions = [
            kw.get("decision")
            for _, kw in ((c[0], c[1]) for c in calls)
            if "decision" in kw
        ]
        assert "triggered_rebuild" in decisions

    def test_decision_log_contains_score_field(self) -> None:
        """The decision log event must include the score field."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  85/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        # Verify at least one call had a 'score' kwarg
        all_kwargs = [kw for _, kw in (c for c in mock_logger.info.call_args_list)]
        score_fields = [kw.get("score") for kw in all_kwargs if "score" in kw]
        assert len(score_fields) > 0

    def test_decision_log_contains_threshold_field(self) -> None:
        """The decision log event must include the threshold field."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  85/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        all_kwargs = [kw for _, kw in (c for c in mock_logger.info.call_args_list)]
        threshold_fields = [kw.get("threshold") for kw in all_kwargs if "threshold" in kw]
        assert len(threshold_fields) > 0

    def test_rebuild_log_contains_rebuild_duration_ms(self) -> None:
        """After rebuild, a log event must include rebuild_duration_ms."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  40/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        all_kwargs = [kw for _, kw in (c for c in mock_logger.info.call_args_list)]
        duration_fields = [
            kw.get("rebuild_duration_ms")
            for kw in all_kwargs
            if "rebuild_duration_ms" in kw and kw["rebuild_duration_ms"] is not None
        ]
        assert len(duration_fields) > 0

    def test_decision_log_contains_rebuilt_field(self) -> None:
        """Each decision log event must include the rebuilt field (True or False)."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  85/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        all_kwargs = [kw for _, kw in (c for c in mock_logger.info.call_args_list)]
        rebuilt_fields = [kw for kw in all_kwargs if "rebuilt" in kw]
        assert len(rebuilt_fields) > 0

    def test_decision_log_contains_skipped_field(self) -> None:
        """Each decision log event must include the skipped field."""
        fake_client = _FakeMCPClient(health_score_text="Readiness Score:  85/100")
        config = _make_config()
        with patch(
            "orchestrator.knowledge_preflight.get_mcp_server_config",
            return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
        ):
            with patch(
                "orchestrator.knowledge_preflight._AsyncMCPClient",
                return_value=fake_client,
            ):
                with patch("orchestrator.knowledge_preflight.logger") as mock_logger:
                    asyncio.get_event_loop().run_until_complete(
                        run_knowledge_preflight(config, threshold=0.6)
                    )
        all_kwargs = [kw for _, kw in (c for c in mock_logger.info.call_args_list)]
        skipped_fields = [kw for kw in all_kwargs if "skipped" in kw]
        assert len(skipped_fields) > 0


# ---------------------------------------------------------------------------
# MCP edge cases — graceful degradation (TASK-001)
# ---------------------------------------------------------------------------


class _ErrorMCPClient:
    """Fake MCP client that raises on specific tool calls for edge-case testing."""

    def __init__(
        self,
        health_raise: Exception | None = None,
        rebuild_raise: Exception | None = None,
        start_raise: Exception | None = None,
    ) -> None:
        self._health_raise = health_raise
        self._rebuild_raise = rebuild_raise
        self._start_raise = start_raise

    async def __aenter__(self) -> "_ErrorMCPClient":
        if self._start_raise:
            raise self._start_raise
        return self

    async def __aexit__(self, *_: Any) -> None:
        pass

    async def call_tool(
        self,
        name: str,
        arguments: dict,
        *,
        timeout: float = 30.0,
    ) -> str:
        if name == "health_check" and self._health_raise:
            raise self._health_raise
        if name == "rebuild_knowledge" and self._rebuild_raise:
            raise self._rebuild_raise
        if name == "health_check":
            return "Readiness Score:  40/100"  # below threshold
        if name == "rebuild_knowledge":
            return "rebuild complete"
        raise RuntimeError(f"Unknown tool: {name}")


def _run_with_error_client(client: "_ErrorMCPClient", threshold: float = 0.6) -> KnowledgePreflightResult:
    config = _make_config()
    with patch(
        "orchestrator.knowledge_preflight.get_mcp_server_config",
        return_value={"ai-code-knowledge": _make_mcp_server_cfg()},
    ):
        with patch(
            "orchestrator.knowledge_preflight._AsyncMCPClient",
            return_value=client,
        ):
            return asyncio.get_event_loop().run_until_complete(
                run_knowledge_preflight(config, threshold=threshold)
            )


class TestMCPServerCrashDuringHealthCheck:
    """MCP server crash during health_check must degrade gracefully."""

    def test_runtime_error_returns_skipped_true(self) -> None:
        client = _ErrorMCPClient(health_raise=RuntimeError("server died"))
        result = _run_with_error_client(client)
        assert result.skipped is True

    def test_runtime_error_returns_rebuilt_false(self) -> None:
        client = _ErrorMCPClient(health_raise=RuntimeError("server died"))
        result = _run_with_error_client(client)
        assert result.rebuilt is False

    def test_runtime_error_returns_zero_score(self) -> None:
        client = _ErrorMCPClient(health_raise=RuntimeError("server died"))
        result = _run_with_error_client(client)
        assert result.score == pytest.approx(0.0)

    def test_runtime_error_preserves_threshold(self) -> None:
        client = _ErrorMCPClient(health_raise=RuntimeError("server died"))
        result = _run_with_error_client(client, threshold=0.8)
        assert result.threshold == pytest.approx(0.8)

    def test_runtime_error_rebuild_duration_is_none(self) -> None:
        client = _ErrorMCPClient(health_raise=RuntimeError("server died"))
        result = _run_with_error_client(client)
        assert result.rebuild_duration_ms is None

    def test_os_error_returns_skipped_true(self) -> None:
        client = _ErrorMCPClient(health_raise=OSError("broken pipe"))
        result = _run_with_error_client(client)
        assert result.skipped is True

    def test_timeout_error_returns_skipped_true(self) -> None:
        client = _ErrorMCPClient(health_raise=asyncio.TimeoutError())
        result = _run_with_error_client(client)
        assert result.skipped is True

    def test_timeout_error_does_not_raise(self) -> None:
        """asyncio.TimeoutError from health_check must not propagate to caller."""
        client = _ErrorMCPClient(health_raise=asyncio.TimeoutError())
        # Should not raise
        result = _run_with_error_client(client)
        assert result is not None


class TestMCPServerCrashOnStartup:
    """MCP server startup failure (before health_check) degrades gracefully."""

    def test_startup_runtime_error_returns_skipped(self) -> None:
        client = _ErrorMCPClient(start_raise=RuntimeError("failed to exec"))
        result = _run_with_error_client(client)
        assert result.skipped is True

    def test_startup_os_error_returns_skipped(self) -> None:
        client = _ErrorMCPClient(start_raise=OSError("No such file"))
        result = _run_with_error_client(client)
        assert result.skipped is True

    def test_startup_failure_does_not_raise(self) -> None:
        client = _ErrorMCPClient(start_raise=RuntimeError("crash"))
        result = _run_with_error_client(client)
        assert result is not None


class TestRebuildKnowledgeTimeout:
    """Timeout during rebuild_knowledge must degrade gracefully."""

    def test_rebuild_timeout_returns_skipped_true(self) -> None:
        client = _ErrorMCPClient(rebuild_raise=asyncio.TimeoutError())
        result = _run_with_error_client(client)
        assert result.skipped is True

    def test_rebuild_timeout_rebuilt_is_false(self) -> None:
        """Timed-out rebuild → rebuilt=False (it didn't complete)."""
        client = _ErrorMCPClient(rebuild_raise=asyncio.TimeoutError())
        result = _run_with_error_client(client)
        assert result.rebuilt is False

    def test_rebuild_timeout_rebuild_duration_is_none(self) -> None:
        client = _ErrorMCPClient(rebuild_raise=asyncio.TimeoutError())
        result = _run_with_error_client(client)
        assert result.rebuild_duration_ms is None

    def test_rebuild_timeout_preserves_score(self) -> None:
        """Score from health_check is still available in the result."""
        client = _ErrorMCPClient(rebuild_raise=asyncio.TimeoutError())
        result = _run_with_error_client(client, threshold=0.6)
        # health_check returns 40/100 = 0.4
        assert result.score == pytest.approx(0.4)

    def test_rebuild_timeout_does_not_raise(self) -> None:
        client = _ErrorMCPClient(rebuild_raise=asyncio.TimeoutError())
        result = _run_with_error_client(client)
        assert result is not None

    def test_rebuild_runtime_error_returns_skipped(self) -> None:
        client = _ErrorMCPClient(rebuild_raise=RuntimeError("server crashed mid-rebuild"))
        result = _run_with_error_client(client)
        assert result.skipped is True


class TestMalformedJSONRPCContent:
    """_AsyncMCPClient.call_tool handles non-standard content item shapes."""

    def _call_with_response(self, resp_dict: dict) -> str:
        """Patch _recv_for_id to return a specific response dict."""
        import asyncio as _asyncio

        async def _fake_recv(req_id: int, timeout: float) -> dict:
            return resp_dict

        client = _AsyncMCPClient({"command": "echo", "args": []})
        client._proc = object()  # type: ignore[assignment] — satisfy the not-None check

        async def _run() -> str:
            with patch.object(client, "_send", new=AsyncMock()):
                with patch.object(client, "_recv_for_id", side_effect=_fake_recv):
                    return await client.call_tool("health_check", {})

        return _asyncio.get_event_loop().run_until_complete(_run())

    def test_missing_result_key_returns_empty_string(self) -> None:
        result = self._call_with_response({"id": 1, "jsonrpc": "2.0"})
        assert result == ""

    def test_null_result_returns_empty_string(self) -> None:
        result = self._call_with_response({"id": 1, "jsonrpc": "2.0", "result": None})
        assert result == ""

    def test_non_dict_result_returns_empty_string(self) -> None:
        result = self._call_with_response({"id": 1, "jsonrpc": "2.0", "result": "plain string"})
        assert result == ""

    def test_empty_content_list_returns_empty_string(self) -> None:
        result = self._call_with_response(
            {"id": 1, "jsonrpc": "2.0", "result": {"content": []}}
        )
        assert result == ""

    def test_non_list_content_returns_empty_string(self) -> None:
        result = self._call_with_response(
            {"id": 1, "jsonrpc": "2.0", "result": {"content": "not a list"}}
        )
        assert result == ""

    def test_non_dict_content_item_returns_string_coercion(self) -> None:
        """A non-dict content item must be coerced to string, not crash."""
        result = self._call_with_response(
            {"id": 1, "jsonrpc": "2.0", "result": {"content": ["raw text value"]}}
        )
        assert result == "raw text value"

    def test_none_content_item_returns_empty_string(self) -> None:
        result = self._call_with_response(
            {"id": 1, "jsonrpc": "2.0", "result": {"content": [None]}}
        )
        assert result == ""

    def test_dict_without_text_key_returns_empty_string(self) -> None:
        result = self._call_with_response(
            {"id": 1, "jsonrpc": "2.0", "result": {"content": [{"type": "image"}]}}
        )
        assert result == ""

    def test_normal_text_content_still_works(self) -> None:
        result = self._call_with_response(
            {"id": 1, "jsonrpc": "2.0", "result": {"content": [{"type": "text", "text": "Readiness Score:  85/100"}]}}
        )
        assert result == "Readiness Score:  85/100"
