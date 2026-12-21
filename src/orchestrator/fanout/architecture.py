"""ArchitectureFanOut: architecture-phase coordinator for parallel specialist architects.

Replaces the single-bottleneck architect with parallelized domain expertise by
spawning up to 5 specialist architects:

Always-on specialists (3):
    1. Senior Next.js Architect — frontend / React / Next.js
    2. Senior Database Architect — schema, indexes, migrations, data access
    3. Senior NestJS Architect — backend services, modules, DI

Conditional specialists (0-2, based on PM artifact scope detection):
    4. Senior Flutter Architect — only if ``detect_mobile_scope`` is True
    5. LLM + Agentic-Tools Architect — only if ``detect_ai_agent_scope`` is True

All specialists execute in a single wave (no inter-specialist dependencies),
use the Opus model tier (consistent with existing architect model routing),
and emit per-specialist sub-artifacts that are reconciled by
:func:`merge_architecture_artifacts` into the unified ``architecture.json``.

Note: Fan-out phases intentionally run from the orchestrator cwd (no worktree)
so they share ``./.claude-flow/memory.db``.  Worktree-isolated engineer memory
sharing is out of scope — track as a follow-up.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.fanout.coordinator import FanOutAgentSpec, FanOutCoordinator
from orchestrator.fanout.merge import merge_architecture_artifacts
from orchestrator.models import AgentRole, ModelTier
from orchestrator.parallel_graph import GraphExecutionResult

if TYPE_CHECKING:
    from orchestrator.models import OrchestratorConfig
    from orchestrator.observability import RunLogger

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Scope detection helpers
# ---------------------------------------------------------------------------

_MOBILE_KEYWORDS: list[str] = [
    "mobile", "ios", "android", "flutter", "dart",
    "cross-platform", "native app", "app store", "play store",
    "responsive mobile", "mobile-first",
]

_AI_AGENT_KEYWORDS: list[str] = [
    "ai", "agent", "tool-use", "tool_use", "llm",
    "agentic", "langchain", "openai", "anthropic",
    "embedding", "vector", "rag", "prompt engineering",
    "mcp", "gpt", "claude",
]

# Pre-compiled patterns for efficient case-insensitive matching.
# Word-boundary matching for short keywords (ai, llm) prevents false
# positives like "email" matching "ai".
_MOBILE_PATTERN: re.Pattern[str] = re.compile(
    "|".join(
        rf"\b{re.escape(kw)}\b" if len(kw) <= 3 else re.escape(kw)
        for kw in _MOBILE_KEYWORDS
    ),
    re.IGNORECASE,
)

_AI_AGENT_PATTERN: re.Pattern[str] = re.compile(
    "|".join(
        rf"\b{re.escape(kw)}\b" if len(kw) <= 3 else re.escape(kw)
        for kw in _AI_AGENT_KEYWORDS
    ),
    re.IGNORECASE,
)


def _extract_searchable_text(pm_artifact: dict[str, Any]) -> str:
    """Flatten a PM artifact dict into a single searchable string.

    Recursively walks the artifact and concatenates all string values
    so that keyword detection works regardless of where terms appear
    (title, description, requirements, acceptance criteria, etc.).
    """

    parts: list[str] = []

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            parts.append(obj)
        elif isinstance(obj, dict):
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item)

    _walk(pm_artifact)
    return " ".join(parts)


def detect_mobile_scope(pm_artifact: dict[str, Any]) -> bool:
    """Return ``True`` if the PM artifact references mobile / Flutter scope.

    Detection is case-insensitive and keyword-based, scanning all string
    values in the artifact (not just top-level fields).
    """
    text = _extract_searchable_text(pm_artifact)
    return bool(_MOBILE_PATTERN.search(text))


def detect_ai_agent_scope(pm_artifact: dict[str, Any]) -> bool:
    """Return ``True`` if the PM artifact references AI / agent / LLM scope.

    Detection is case-insensitive and keyword-based, scanning all string
    values in the artifact (not just top-level fields).
    """
    text = _extract_searchable_text(pm_artifact)
    return bool(_AI_AGENT_PATTERN.search(text))


# ---------------------------------------------------------------------------
# Specialist prompt prefixes
# ---------------------------------------------------------------------------

_SPECIALIST_PROMPTS: dict[str, str] = {
    AgentRole.NEXTJS_ARCHITECT.value: (
        "You are a Senior Frontend Architect focused on React/Next.js stack. "
        "Your expertise covers:\n"
        "- Next.js App Router, Server Components, and SSR/SSG strategies\n"
        "- React component architecture, state management, and data fetching patterns\n"
        "- Frontend build tooling, bundling, and performance optimization\n"
        "- Tailwind CSS, design-system integration, and responsive layouts\n"
        "- Client-side routing, middleware, and API route handlers\n\n"
        "Focus your architecture output on frontend components, pages, client/server "
        "boundaries, data-fetching patterns, and UI state management."
    ),
    AgentRole.DATABASE_ARCHITECT_SPECIALIST.value: (
        "You are a Senior Database Architect focused on schema design, indexes, "
        "migrations, and data access patterns. Your expertise covers:\n"
        "- Relational schema design (PostgreSQL, MySQL) and normalization\n"
        "- Index strategy, query optimization, and execution plan analysis\n"
        "- Migration planning, versioning, and zero-downtime schema changes\n"
        "- ORM configuration (Prisma, TypeORM, Drizzle) and repository patterns\n"
        "- Data integrity constraints, triggers, and stored procedures\n"
        "- Caching strategies (Redis, in-memory) and data access layers\n\n"
        "Focus your architecture output on data models, entity relationships, "
        "migration strategy, indexing plan, and data access patterns."
    ),
    AgentRole.NESTJS_ARCHITECT.value: (
        "You are a Senior Backend Architect focused on NestJS and server-side "
        "services. Your expertise covers:\n"
        "- NestJS module architecture, dependency injection, and providers\n"
        "- RESTful API design, GraphQL resolvers, and WebSocket gateways\n"
        "- Authentication (JWT, OAuth2, Passport) and authorization (RBAC, ABAC)\n"
        "- Guards, interceptors, pipes, middleware, and exception filters\n"
        "- Microservice patterns, message queues, and event-driven architecture\n"
        "- API versioning, rate limiting, and request validation (class-validator)\n\n"
        "Focus your architecture output on backend service modules, API endpoints, "
        "auth/authz design, service dependencies, and integration patterns."
    ),
    AgentRole.FLUTTER_ARCHITECT.value: (
        "You are a Senior Flutter/Mobile Architect focused on cross-platform "
        "mobile development. Your expertise covers:\n"
        "- Flutter widget architecture, state management (Riverpod, Bloc, Provider)\n"
        "- Platform-specific integration (iOS/Android native code, platform channels)\n"
        "- Mobile navigation patterns, deep linking, and routing\n"
        "- Offline-first strategies, local storage, and data synchronization\n"
        "- App store deployment, CI/CD for mobile, and release management\n"
        "- Mobile performance profiling, memory management, and battery optimization\n\n"
        "Focus your architecture output on mobile app structure, screen flows, "
        "state management, API integration, and platform-specific considerations."
    ),
    AgentRole.LLM_AGENTIC_ARCHITECT.value: (
        "You are a Senior LLM + Agentic-Tools Architect focused on AI/agent "
        "systems. Your expertise covers:\n"
        "- LLM integration patterns (prompt engineering, chain-of-thought, tool use)\n"
        "- Agent frameworks (LangChain, CrewAI, Autogen) and orchestration patterns\n"
        "- RAG pipelines, vector databases, and embedding strategies\n"
        "- MCP (Model Context Protocol) server/tool design and integration\n"
        "- Token budget management, caching, and cost optimization\n"
        "- Safety guardrails, output validation, and hallucination mitigation\n\n"
        "Focus your architecture output on AI/agent components, LLM integration "
        "points, tool-use patterns, data pipelines, and safety mechanisms."
    ),
}


# ---------------------------------------------------------------------------
# Specialist spec builders
# ---------------------------------------------------------------------------


def _build_specialist_spec(
    role: AgentRole,
    feature_request: str,
    pm_artifact: dict[str, Any],
) -> FanOutAgentSpec:
    """Build a :class:`FanOutAgentSpec` for a single specialist architect.

    Each specialist receives:
    - Its domain-specific prompt prefix from ``_SPECIALIST_PROMPTS``.
    - The full feature request text for context.
    - A JSON summary of the PM artifact for grounding.
    - The Opus model tier (consistent with existing architect routing).
    - No inter-specialist dependencies (all execute in one wave).
    """
    prompt_prefix = _SPECIALIST_PROMPTS.get(role.value, "")
    namespace_key = f"arch/{role.value}"

    # Build the full prompt
    prompt_parts: list[str] = []
    if prompt_prefix:
        prompt_parts.append(prompt_prefix)

    prompt_parts.append(
        "\n\n## Feature Request\n\n"
        f"{feature_request}\n"
    )

    prompt_parts.append(
        "\n\n## PM Artifact (Product Requirements)\n\n"
        f"```json\n{json.dumps(pm_artifact, indent=2, default=str)}\n```\n"
    )

    prompt_parts.append(
        "\n\n## Instructions\n\n"
        "Produce a JSON architecture sub-artifact for your domain with the "
        "following top-level keys:\n"
        "- `components`: list of component objects (name, responsibility, interfaces, dependencies)\n"
        "- `data_flow`: list of data-flow objects (from, to, data, trigger)\n"
        "- `tech_decisions`: list of tech-decision objects (decision, rationale, alternatives_considered)\n"
        "- `constraints`: list of constraint strings\n"
        "- `directory_structure`: list of directory path strings\n\n"
        "Focus ONLY on your domain of expertise. Other specialists handle "
        "the remaining domains. Your output will be merged with theirs.\n"
    )

    return FanOutAgentSpec(
        agent_id=role.value,
        namespace_key=namespace_key,
        role=role.value,
        prompt="\n".join(prompt_parts),
        depends_on=[],  # All specialists execute in parallel — single wave
        model=ModelTier.OPUS,
    )


def _build_agent_specs(
    feature_request: str,
    pm_artifact: dict[str, Any],
) -> list[FanOutAgentSpec]:
    """Build the list of specialist agent specs based on scope detection.

    Always includes the 3 core specialists (Next.js, Database, NestJS).
    Conditionally adds Flutter and LLM/Agentic specialists based on
    keyword detection in the PM artifact.

    Returns:
        List of :class:`FanOutAgentSpec` objects, one per specialist.
    """
    # --- Always-on specialists ---
    specs: list[FanOutAgentSpec] = [
        _build_specialist_spec(AgentRole.NEXTJS_ARCHITECT, feature_request, pm_artifact),
        _build_specialist_spec(AgentRole.DATABASE_ARCHITECT_SPECIALIST, feature_request, pm_artifact),
        _build_specialist_spec(AgentRole.NESTJS_ARCHITECT, feature_request, pm_artifact),
    ]

    # --- Conditional: Flutter ---
    if detect_mobile_scope(pm_artifact):
        logger.info("Mobile scope detected — spawning Flutter Architect")
        specs.append(
            _build_specialist_spec(AgentRole.FLUTTER_ARCHITECT, feature_request, pm_artifact)
        )
    else:
        logger.info("No mobile scope detected — skipping Flutter Architect")

    # --- Conditional: LLM / Agentic ---
    if detect_ai_agent_scope(pm_artifact):
        logger.info("AI/agent scope detected — spawning LLM + Agentic Architect")
        specs.append(
            _build_specialist_spec(AgentRole.LLM_AGENTIC_ARCHITECT, feature_request, pm_artifact)
        )
    else:
        logger.info("No AI/agent scope detected — skipping LLM + Agentic Architect")

    return specs


# ---------------------------------------------------------------------------
# Merge helper
# ---------------------------------------------------------------------------


async def _merge_fn(results: list[GraphExecutionResult]) -> dict[str, Any]:
    """Merge function passed to :meth:`FanOutCoordinator.dispatch`.

    Extracts sub-artifacts from per-agent results, tags each with its
    source specialist, and delegates to :func:`merge_architecture_artifacts`.
    """
    sub_artifacts: list[dict[str, Any]] = []

    for result in results:
        if not result.success:
            logger.warning(
                "Skipping failed agent '%s' in architecture merge: %s",
                result.task_id,
                result.error,
            )
            continue

        # The agent result is an AgentResult; extract the artifact dict
        agent_result = result.result
        artifact_data: dict[str, Any] | None = None

        if isinstance(agent_result, dict):
            artifact_data = agent_result
        elif hasattr(agent_result, "output"):
            # AgentResult.output may be the raw JSON string or dict
            output = agent_result.output
            if isinstance(output, dict):
                artifact_data = output
            elif isinstance(output, str):
                try:
                    artifact_data = json.loads(output)
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "Could not parse agent '%s' output as JSON; wrapping as components",
                        result.task_id,
                    )
                    artifact_data = {
                        "components": [],
                        "data_flow": [],
                        "tech_decisions": [],
                        "constraints": [],
                    }

        if artifact_data is None:
            artifact_data = {
                "components": [],
                "data_flow": [],
                "tech_decisions": [],
                "constraints": [],
            }

        # Tag with source specialist for conflict resolution
        artifact_data["_source_specialist"] = result.task_id
        sub_artifacts.append(artifact_data)

    if not sub_artifacts:
        raise ValueError(
            "All architecture specialists failed — cannot produce architecture artifact"
        )

    return merge_architecture_artifacts(sub_artifacts)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def run_architecture_fanout(
    config: OrchestratorConfig,
    workspace: Path,
    feature_request: str,
    pm_artifact: dict[str, Any],
    *,
    run_logger: RunLogger | None = None,
) -> dict[str, Any] | None:
    """Run the architecture fan-out phase with parallel specialist architects.

    Parameters
    ----------
    config:
        Orchestrator configuration (concurrency, speed mode, etc.).
    workspace:
        Path to the workspace directory containing artifacts.
    feature_request:
        The raw feature request text for specialist context.
    pm_artifact:
        The PM-produced artifact dict (PRD) used for scope detection
        and seeding specialist prompts.
    run_logger:
        Optional ``RunLogger`` for structured event logging.

    Returns
    -------
    dict[str, Any] | None
        The merged, schema-validated architecture artifact, or ``None``
        if speed_mode is ``turbo`` (signalling fallback to single-agent).
    """
    coordinator = FanOutCoordinator(
        phase_name="architecture",
        config=config,
        workspace=workspace,
        run_logger=run_logger,
    )

    # --- Seed memory with upstream context ---
    await coordinator.seed_memory(
        upstream_data={
            "feature_request": feature_request,
            "pm_artifact": pm_artifact,
        },
    )

    # --- Build specialist agent specs ---
    agents = _build_agent_specs(feature_request, pm_artifact)

    logger.info(
        "Architecture fan-out: dispatching %d specialists: %s",
        len(agents),
        [a.agent_id for a in agents],
    )

    # --- Dispatch ---
    dispatch_result = await coordinator.dispatch(agents=agents, merge_fn=_merge_fn)

    if dispatch_result is None:
        # turbo mode — caller falls back to single-agent path
        return None

    logger.info(
        "Architecture fan-out complete: %d specialists, %d waves, %.1fms total",
        dispatch_result.telemetry.agent_count,
        dispatch_result.telemetry.wave_count,
        dispatch_result.telemetry.total_phase_duration_ms,
    )

    return dispatch_result.artifact
