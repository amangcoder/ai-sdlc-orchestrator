"""Unit tests for src/orchestrator/fanout/architecture.py.

Covers scope detection, specialist spec building, merge function,
run_architecture_fanout orchestration, and edge cases.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.fanout.architecture import (
    _AI_AGENT_KEYWORDS,
    _MOBILE_KEYWORDS,
    _SPECIALIST_PROMPTS,
    _build_agent_specs,
    _build_specialist_spec,
    _extract_searchable_text,
    _merge_fn,
    detect_ai_agent_scope,
    detect_mobile_scope,
    run_architecture_fanout,
)
from orchestrator.fanout.coordinator import FanOutAgentSpec
from orchestrator.models import AgentRole, ModelTier, SpeedMode
from orchestrator.parallel_graph import GraphExecutionResult


# ===================================================================
# Helpers / fixtures
# ===================================================================


def _pm_artifact(**overrides: Any) -> dict[str, Any]:
    """Build a minimal PM artifact dict with optional overrides."""
    base: dict[str, Any] = {
        "title": "Test Feature",
        "overview": "A test feature description.",
        "goals": ["Goal 1"],
        "requirements": [
            {
                "id": "REQ-001",
                "description": "Some requirement",
                "priority": "must-have",
            }
        ],
    }
    base.update(overrides)
    return base


def _make_config(
    speed_mode: SpeedMode = SpeedMode.STANDARD,
    max_concurrent: int = 5,
) -> MagicMock:
    """Create a mock OrchestratorConfig."""
    config = MagicMock()
    config.speed_mode = speed_mode
    config.max_concurrent_agents = max_concurrent
    config.knowledge_context = None
    config.knowledge = None
    config.workspace_root = "/tmp/test"
    config.claude_flow = MagicMock()
    config.claude_flow.enabled = False
    return config


# ===================================================================
# _extract_searchable_text
# ===================================================================


class TestExtractSearchableText:
    def test_flat_dict(self) -> None:
        text = _extract_searchable_text({"a": "hello", "b": "world"})
        assert "hello" in text
        assert "world" in text

    def test_nested_dict(self) -> None:
        text = _extract_searchable_text({"a": {"b": {"c": "deep"}}})
        assert "deep" in text

    def test_list_values(self) -> None:
        text = _extract_searchable_text({"items": ["one", "two", "three"]})
        assert "one" in text
        assert "three" in text

    def test_mixed_types(self) -> None:
        text = _extract_searchable_text(
            {"a": 123, "b": True, "c": None, "d": "text"}
        )
        assert "text" in text
        # Non-string values are silently skipped
        assert "123" not in text

    def test_empty_dict(self) -> None:
        text = _extract_searchable_text({})
        assert text == ""


# ===================================================================
# detect_mobile_scope
# ===================================================================


class TestDetectMobileScope:
    def test_returns_true_for_mobile_keyword(self) -> None:
        assert detect_mobile_scope(_pm_artifact(overview="Build a mobile app"))

    def test_returns_true_for_ios_keyword(self) -> None:
        assert detect_mobile_scope(_pm_artifact(overview="iOS native support"))

    def test_returns_true_for_android_keyword(self) -> None:
        assert detect_mobile_scope(
            _pm_artifact(overview="Needs Android deployment")
        )

    def test_returns_true_for_flutter_keyword(self) -> None:
        assert detect_mobile_scope(_pm_artifact(overview="Built with Flutter"))

    def test_returns_false_for_no_mobile_keywords(self) -> None:
        assert not detect_mobile_scope(
            _pm_artifact(overview="Web dashboard for admin users")
        )

    def test_case_insensitive(self) -> None:
        assert detect_mobile_scope(_pm_artifact(overview="MOBILE application"))
        assert detect_mobile_scope(_pm_artifact(overview="Flutter App"))

    def test_keyword_in_nested_field(self) -> None:
        artifact = _pm_artifact(
            requirements=[{"description": "Support iOS and Android"}]
        )
        assert detect_mobile_scope(artifact)

    def test_dart_keyword(self) -> None:
        assert detect_mobile_scope(_pm_artifact(overview="Written in Dart"))

    def test_cross_platform_keyword(self) -> None:
        assert detect_mobile_scope(
            _pm_artifact(overview="Cross-platform deployment")
        )


# ===================================================================
# detect_ai_agent_scope
# ===================================================================


class TestDetectAIAgentScope:
    def test_returns_true_for_ai_keyword(self) -> None:
        assert detect_ai_agent_scope(
            _pm_artifact(overview="AI powered recommendations")
        )

    def test_returns_true_for_agent_keyword(self) -> None:
        assert detect_ai_agent_scope(
            _pm_artifact(overview="Multi-agent pipeline")
        )

    def test_returns_true_for_llm_keyword(self) -> None:
        assert detect_ai_agent_scope(_pm_artifact(overview="Uses LLM for analysis"))

    def test_returns_true_for_tool_use(self) -> None:
        assert detect_ai_agent_scope(
            _pm_artifact(overview="Supports tool-use patterns")
        )

    def test_returns_true_for_rag(self) -> None:
        assert detect_ai_agent_scope(
            _pm_artifact(overview="RAG pipeline for document search")
        )

    def test_returns_false_for_no_ai_keywords(self) -> None:
        assert not detect_ai_agent_scope(
            _pm_artifact(overview="Standard CRUD web application")
        )

    def test_case_insensitive(self) -> None:
        assert detect_ai_agent_scope(_pm_artifact(overview="AGENT framework"))
        assert detect_ai_agent_scope(_pm_artifact(overview="Llm Integration"))

    def test_keyword_in_nested_field(self) -> None:
        artifact = _pm_artifact(
            requirements=[{"description": "Integrate with OpenAI API"}]
        )
        assert detect_ai_agent_scope(artifact)

    def test_mcp_keyword(self) -> None:
        assert detect_ai_agent_scope(
            _pm_artifact(overview="MCP server integration")
        )

    def test_agentic_keyword(self) -> None:
        assert detect_ai_agent_scope(
            _pm_artifact(overview="Agentic workflow design")
        )

    def test_ai_word_boundary(self) -> None:
        """'ai' should match as a word, not inside 'email'."""
        assert not detect_ai_agent_scope(
            _pm_artifact(overview="Send email notifications")
        )
        assert detect_ai_agent_scope(
            _pm_artifact(overview="AI powered email service")
        )


# ===================================================================
# _build_specialist_spec
# ===================================================================


class TestBuildSpecialistSpec:
    def test_uses_opus_model(self) -> None:
        spec = _build_specialist_spec(
            AgentRole.NEXTJS_ARCHITECT, "feature", _pm_artifact()
        )
        assert spec.model == ModelTier.OPUS

    def test_namespace_key_format(self) -> None:
        spec = _build_specialist_spec(
            AgentRole.DATABASE_ARCHITECT_SPECIALIST, "feature", _pm_artifact()
        )
        assert spec.namespace_key == "arch/database_architect_specialist"

    def test_agent_id_matches_role_value(self) -> None:
        spec = _build_specialist_spec(
            AgentRole.NESTJS_ARCHITECT, "feature", _pm_artifact()
        )
        assert spec.agent_id == "nestjs_architect"

    def test_no_dependencies(self) -> None:
        spec = _build_specialist_spec(
            AgentRole.NEXTJS_ARCHITECT, "feature", _pm_artifact()
        )
        assert spec.depends_on == []

    def test_prompt_contains_prefix(self) -> None:
        spec = _build_specialist_spec(
            AgentRole.NEXTJS_ARCHITECT, "feature", _pm_artifact()
        )
        assert "Senior Frontend Architect" in spec.prompt

    def test_prompt_contains_feature_request(self) -> None:
        spec = _build_specialist_spec(
            AgentRole.NEXTJS_ARCHITECT, "Build a dashboard", _pm_artifact()
        )
        assert "Build a dashboard" in spec.prompt

    def test_prompt_contains_pm_artifact(self) -> None:
        artifact = _pm_artifact(title="Cool Feature")
        spec = _build_specialist_spec(
            AgentRole.NEXTJS_ARCHITECT, "feature", artifact
        )
        assert "Cool Feature" in spec.prompt

    def test_all_specialists_have_prompts(self) -> None:
        """Every specialist role should have a prompt prefix defined."""
        for role_value in [
            AgentRole.NEXTJS_ARCHITECT.value,
            AgentRole.DATABASE_ARCHITECT_SPECIALIST.value,
            AgentRole.NESTJS_ARCHITECT.value,
            AgentRole.FLUTTER_ARCHITECT.value,
            AgentRole.LLM_AGENTIC_ARCHITECT.value,
        ]:
            assert role_value in _SPECIALIST_PROMPTS


# ===================================================================
# _build_agent_specs
# ===================================================================


class TestBuildAgentSpecs:
    def test_always_spawns_3_core_specialists(self) -> None:
        specs = _build_agent_specs("feature", _pm_artifact())
        ids = [s.agent_id for s in specs]
        assert "nextjs_architect" in ids
        assert "database_architect_specialist" in ids
        assert "nestjs_architect" in ids

    def test_spawns_flutter_when_mobile_detected(self) -> None:
        specs = _build_agent_specs(
            "feature", _pm_artifact(overview="Build a mobile app with Flutter")
        )
        ids = [s.agent_id for s in specs]
        assert "flutter_architect" in ids

    def test_no_flutter_when_no_mobile(self) -> None:
        specs = _build_agent_specs(
            "feature", _pm_artifact(overview="Standard web app")
        )
        ids = [s.agent_id for s in specs]
        assert "flutter_architect" not in ids

    def test_spawns_llm_when_ai_detected(self) -> None:
        specs = _build_agent_specs(
            "feature", _pm_artifact(overview="AI agent with tool-use")
        )
        ids = [s.agent_id for s in specs]
        assert "llm_agentic_architect" in ids

    def test_no_llm_when_no_ai(self) -> None:
        specs = _build_agent_specs(
            "feature", _pm_artifact(overview="Standard web app")
        )
        ids = [s.agent_id for s in specs]
        assert "llm_agentic_architect" not in ids

    def test_spawns_both_conditional_when_both_detected(self) -> None:
        specs = _build_agent_specs(
            "feature",
            _pm_artifact(overview="Mobile AI agent app with Flutter and LLM"),
        )
        ids = [s.agent_id for s in specs]
        assert "flutter_architect" in ids
        assert "llm_agentic_architect" in ids
        assert len(specs) == 5

    def test_all_use_opus(self) -> None:
        specs = _build_agent_specs(
            "feature",
            _pm_artifact(overview="Mobile AI agent app with Flutter and LLM"),
        )
        for spec in specs:
            assert spec.model == ModelTier.OPUS

    def test_all_have_no_dependencies(self) -> None:
        specs = _build_agent_specs(
            "feature",
            _pm_artifact(overview="Mobile AI agent app with Flutter and LLM"),
        )
        for spec in specs:
            assert spec.depends_on == []

    def test_minimum_3_specialists(self) -> None:
        specs = _build_agent_specs("feature", _pm_artifact())
        assert len(specs) >= 3


# ===================================================================
# _merge_fn
# ===================================================================


class TestMergeFn:
    @pytest.mark.asyncio
    async def test_extracts_dict_results(self) -> None:
        results = [
            GraphExecutionResult(
                task_id="nextjs_architect",
                success=True,
                result={
                    "components": [
                        {
                            "name": "Frontend",
                            "responsibility": "UI",
                            "interfaces": [],
                            "dependencies": [],
                        }
                    ],
                    "data_flow": [
                        {"from": "A", "to": "B", "data": "d", "trigger": "t"}
                    ],
                    "tech_decisions": [
                        {"decision": "Use Next.js", "rationale": "SSR"}
                    ],
                    "constraints": [],
                },
                error=None,
                duration_ms=100.0,
            ),
            GraphExecutionResult(
                task_id="database_architect_specialist",
                success=True,
                result={
                    "components": [
                        {
                            "name": "Database",
                            "responsibility": "Storage",
                            "interfaces": [],
                            "dependencies": [],
                        }
                    ],
                    "data_flow": [
                        {"from": "C", "to": "D", "data": "d2", "trigger": "t2"}
                    ],
                    "tech_decisions": [
                        {"decision": "Use PostgreSQL", "rationale": "ACID"}
                    ],
                    "constraints": [],
                },
                error=None,
                duration_ms=150.0,
            ),
        ]
        merged = await _merge_fn(results)
        assert "components" in merged
        assert "data_flow" in merged
        assert "tech_decisions" in merged
        assert len(merged["components"]) == 2

    @pytest.mark.asyncio
    async def test_skips_failed_agents(self) -> None:
        results = [
            GraphExecutionResult(
                task_id="nextjs_architect",
                success=True,
                result={
                    "components": [
                        {
                            "name": "Frontend",
                            "responsibility": "UI",
                            "interfaces": [],
                            "dependencies": [],
                        }
                    ],
                    "data_flow": [
                        {"from": "A", "to": "B", "data": "d", "trigger": "t"}
                    ],
                    "tech_decisions": [
                        {"decision": "Use Next.js", "rationale": "SSR"}
                    ],
                    "constraints": [],
                },
                error=None,
                duration_ms=100.0,
            ),
            GraphExecutionResult(
                task_id="database_architect_specialist",
                success=False,
                result=None,
                error="Agent failed",
                duration_ms=50.0,
            ),
        ]
        merged = await _merge_fn(results)
        assert len(merged["components"]) == 1

    @pytest.mark.asyncio
    async def test_all_failed_raises(self) -> None:
        results = [
            GraphExecutionResult(
                task_id="nextjs_architect",
                success=False,
                result=None,
                error="Failed",
                duration_ms=10.0,
            ),
        ]
        with pytest.raises(ValueError, match="All architecture specialists failed"):
            await _merge_fn(results)

    @pytest.mark.asyncio
    async def test_handles_agent_result_with_output_attr(self) -> None:
        """When result has an .output attribute with a dict, extract it."""
        agent_result = MagicMock()
        agent_result.output = {
            "components": [
                {
                    "name": "Backend",
                    "responsibility": "API",
                    "interfaces": [],
                    "dependencies": [],
                }
            ],
            "data_flow": [
                {"from": "X", "to": "Y", "data": "d", "trigger": "t"}
            ],
            "tech_decisions": [
                {"decision": "Use NestJS", "rationale": "DI"}
            ],
            "constraints": [],
        }
        results = [
            GraphExecutionResult(
                task_id="nestjs_architect",
                success=True,
                result=agent_result,
                error=None,
                duration_ms=120.0,
            ),
        ]
        merged = await _merge_fn(results)
        assert any(c["name"] == "Backend" for c in merged["components"])

    @pytest.mark.asyncio
    async def test_handles_agent_result_with_json_string_output(self) -> None:
        """When result has an .output attribute with a JSON string, parse it."""
        sub_artifact = {
            "components": [
                {
                    "name": "Parser",
                    "responsibility": "Parse",
                    "interfaces": [],
                    "dependencies": [],
                }
            ],
            "data_flow": [
                {"from": "P", "to": "Q", "data": "d", "trigger": "t"}
            ],
            "tech_decisions": [
                {"decision": "JSON parsing", "rationale": "Standard"}
            ],
            "constraints": [],
        }
        agent_result = MagicMock()
        agent_result.output = json.dumps(sub_artifact)
        results = [
            GraphExecutionResult(
                task_id="nextjs_architect",
                success=True,
                result=agent_result,
                error=None,
                duration_ms=100.0,
            ),
        ]
        merged = await _merge_fn(results)
        assert any(c["name"] == "Parser" for c in merged["components"])

    @pytest.mark.asyncio
    async def test_tags_source_specialist(self) -> None:
        """Each sub-artifact should be tagged with _source_specialist."""
        results = [
            GraphExecutionResult(
                task_id="nestjs_architect",
                success=True,
                result={
                    "components": [
                        {
                            "name": "Service",
                            "responsibility": "Logic",
                            "interfaces": [],
                            "dependencies": [],
                        }
                    ],
                    "data_flow": [
                        {"from": "A", "to": "B", "data": "d", "trigger": "t"}
                    ],
                    "tech_decisions": [],
                    "constraints": [],
                },
                error=None,
                duration_ms=100.0,
            ),
        ]
        merged = await _merge_fn(results)
        # merge_metadata should include the specialist
        assert "merge_metadata" in merged
        assert "nestjs_architect" in merged["merge_metadata"]["source_specialists"]


# ===================================================================
# run_architecture_fanout
# ===================================================================


class TestRunArchitectureFanout:
    @pytest.mark.asyncio
    async def test_turbo_returns_none(self) -> None:
        """Turbo speed mode should skip fan-out and return None."""
        config = _make_config(speed_mode=SpeedMode.TURBO)
        result = await run_architecture_fanout(
            config=config,
            workspace=MagicMock(),
            feature_request="feature",
            pm_artifact=_pm_artifact(),
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_seeds_memory_before_dispatch(self) -> None:
        """Coordinator should seed memory with upstream context."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as mock_coordinator_cls:
            mock_coordinator = AsyncMock()
            mock_coordinator_cls.return_value = mock_coordinator
            mock_coordinator.dispatch.return_value = None

            await run_architecture_fanout(
                config=config,
                workspace=MagicMock(),
                feature_request="Build feature",
                pm_artifact=_pm_artifact(),
            )

            # Verify seed_memory was called
            mock_coordinator.seed_memory.assert_awaited_once()
            call_args = mock_coordinator.seed_memory.call_args
            upstream = call_args.kwargs.get(
                "upstream_data", call_args.args[0] if call_args.args else {}
            )
            assert "feature_request" in upstream
            assert "pm_artifact" in upstream

    @pytest.mark.asyncio
    async def test_dispatches_correct_agents(self) -> None:
        """Should dispatch at least 3 core specialists."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as mock_coordinator_cls:
            mock_coordinator = AsyncMock()
            mock_coordinator_cls.return_value = mock_coordinator
            mock_coordinator.dispatch.return_value = None

            await run_architecture_fanout(
                config=config,
                workspace=MagicMock(),
                feature_request="feature",
                pm_artifact=_pm_artifact(),
            )

            # Verify dispatch was called with agents
            mock_coordinator.dispatch.assert_awaited_once()
            call_args = mock_coordinator.dispatch.call_args
            agents = call_args.kwargs.get(
                "agents", call_args.args[0] if call_args.args else []
            )
            agent_ids = [a.agent_id for a in agents]
            assert "nextjs_architect" in agent_ids
            assert "database_architect_specialist" in agent_ids
            assert "nestjs_architect" in agent_ids

    @pytest.mark.asyncio
    async def test_returns_artifact_from_dispatch(self) -> None:
        """Should return the merged artifact from dispatch result."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        mock_dispatch_result = MagicMock()
        mock_dispatch_result.artifact = {"components": [], "data_flow": [], "tech_decisions": []}
        mock_dispatch_result.telemetry = MagicMock()
        mock_dispatch_result.telemetry.agent_count = 3
        mock_dispatch_result.telemetry.wave_count = 1
        mock_dispatch_result.telemetry.total_phase_duration_ms = 5000.0

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as mock_coordinator_cls:
            mock_coordinator = AsyncMock()
            mock_coordinator_cls.return_value = mock_coordinator
            mock_coordinator.dispatch.return_value = mock_dispatch_result

            result = await run_architecture_fanout(
                config=config,
                workspace=MagicMock(),
                feature_request="feature",
                pm_artifact=_pm_artifact(),
            )

            assert result == mock_dispatch_result.artifact

    @pytest.mark.asyncio
    async def test_passes_merge_fn(self) -> None:
        """The merge_fn passed to dispatch should be _merge_fn."""
        config = _make_config(speed_mode=SpeedMode.STANDARD)

        with patch(
            "orchestrator.fanout.architecture.FanOutCoordinator"
        ) as mock_coordinator_cls:
            mock_coordinator = AsyncMock()
            mock_coordinator_cls.return_value = mock_coordinator
            mock_coordinator.dispatch.return_value = None

            await run_architecture_fanout(
                config=config,
                workspace=MagicMock(),
                feature_request="feature",
                pm_artifact=_pm_artifact(),
            )

            call_args = mock_coordinator.dispatch.call_args
            merge_fn_arg = call_args.kwargs.get(
                "merge_fn", call_args.args[1] if len(call_args.args) > 1 else None
            )
            assert merge_fn_arg is _merge_fn


# ===================================================================
# Prompt prefix content checks
# ===================================================================


class TestPromptPrefixes:
    def test_nextjs_prompt_mentions_react(self) -> None:
        prompt = _SPECIALIST_PROMPTS[AgentRole.NEXTJS_ARCHITECT.value]
        assert "React" in prompt
        assert "Next.js" in prompt

    def test_database_prompt_mentions_schema(self) -> None:
        prompt = _SPECIALIST_PROMPTS[AgentRole.DATABASE_ARCHITECT_SPECIALIST.value]
        assert "schema" in prompt.lower()
        assert "migration" in prompt.lower()

    def test_nestjs_prompt_mentions_di(self) -> None:
        prompt = _SPECIALIST_PROMPTS[AgentRole.NESTJS_ARCHITECT.value]
        assert "dependency injection" in prompt.lower()
        assert "NestJS" in prompt

    def test_flutter_prompt_mentions_mobile(self) -> None:
        prompt = _SPECIALIST_PROMPTS[AgentRole.FLUTTER_ARCHITECT.value]
        assert "Flutter" in prompt
        assert "mobile" in prompt.lower()

    def test_llm_prompt_mentions_agent(self) -> None:
        prompt = _SPECIALIST_PROMPTS[AgentRole.LLM_AGENTIC_ARCHITECT.value]
        assert "LLM" in prompt
        assert "agent" in prompt.lower()


# ===================================================================
# Keyword lists coverage
# ===================================================================


class TestKeywordLists:
    def test_mobile_keywords_non_empty(self) -> None:
        assert len(_MOBILE_KEYWORDS) >= 5

    def test_ai_agent_keywords_non_empty(self) -> None:
        assert len(_AI_AGENT_KEYWORDS) >= 5

    def test_mobile_has_essential_keywords(self) -> None:
        for kw in ["mobile", "ios", "android", "flutter"]:
            assert kw in _MOBILE_KEYWORDS

    def test_ai_has_essential_keywords(self) -> None:
        for kw in ["ai", "agent", "llm", "tool-use"]:
            assert kw in _AI_AGENT_KEYWORDS
