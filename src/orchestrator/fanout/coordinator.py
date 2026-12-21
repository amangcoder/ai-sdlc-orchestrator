"""FanOutCoordinator: generic phase coordinator for parallel agent fan-out.

Orchestrates the complete fan-out lifecycle for any pipeline phase:
1. Seed claude-flow memory with upstream context (PRD, requirements, etc.)
2. Register agent namespaces to prevent collisions
3. Build a DAG from agent dependency edges
4. Dispatch agents in topological waves via ParallelGraphExecutor
5. Collect results and record telemetry
6. Invoke a caller-supplied merge function to produce the unified phase artifact

Phase-specific coordinators (ArchitectureFanOut, TaskBreakdownFanOut, etc.)
delegate to this class rather than reimplementing dispatch logic.

Speed-mode branching: turbo returns ``None`` immediately (signalling the caller
to fall back to the existing single-agent path).  All other modes dispatch
normally.

Note: Fan-out phases intentionally run from the orchestrator cwd (no worktree)
so they share ``./.claude-flow/memory.db``.  Worktree-isolated engineer memory
sharing is out of scope — track as a follow-up.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from orchestrator.agents import AgentInvocation, invoke_agent
from orchestrator.fanout.memory_namespace import MemoryNamespaceManager
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.models import ModelTier, SpeedMode
from orchestrator.parallel_graph import (
    GraphExecutionResult,
    GraphNode,
    ParallelGraphExecutor,
)

if TYPE_CHECKING:
    from orchestrator.models import OrchestratorConfig
    from orchestrator.observability import RunLogger

logger = logging.getLogger(__name__)


# ── Data classes ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class FanOutAgentSpec:
    """Specification for a single fan-out agent.

    Attributes:
        agent_id:      Unique identifier for this agent within the phase.
        namespace_key: Scoped key for claude-flow memory writes
                       (e.g. ``arch/frontend``, ``tasks/TASK-001``).
        role:          Agent role string matching ``AgentRole`` values.
        prompt:        Full prompt to send to the agent.
        depends_on:    List of ``agent_id`` values this agent depends on.
        model:         Model tier to use (default: SONNET).
    """

    agent_id: str
    namespace_key: str
    role: str
    prompt: str
    depends_on: list[str] = field(default_factory=list)
    model: ModelTier = ModelTier.SONNET


@dataclass
class FanOutDispatchResult:
    """Return value from :meth:`FanOutCoordinator.dispatch`.

    Attributes:
        artifact:  The merged artifact produced by ``merge_fn``.
        telemetry: Structured execution metrics for this fan-out phase.
        results:   Per-agent execution results from the graph executor.
    """

    artifact: Any
    telemetry: FanOutTelemetry
    results: list[GraphExecutionResult]


# ── Coordinator ──────────────────────────────────────────────────────────────


class FanOutCoordinator:
    """Generic phase coordinator for parallel agent fan-out.

    Parameters
    ----------
    phase_name:
        Pipeline phase identifier (e.g. ``"architecture"``, ``"task_breakdown"``).
    config:
        Orchestrator configuration (provides concurrency limits, speed mode, etc.).
    workspace:
        Path to the workspace directory containing artifacts.
    run_logger:
        Optional ``RunLogger`` for structured event logging.
    """

    def __init__(
        self,
        phase_name: str,
        config: OrchestratorConfig,
        workspace: Path,
        run_logger: RunLogger | None = None,
    ) -> None:
        self.phase_name = phase_name
        self.config = config
        self.workspace = workspace
        self.run_logger = run_logger
        self._namespace_mgr = MemoryNamespaceManager(phase=phase_name)

    # ── Seed memory ──────────────────────────────────────────────────────

    async def seed_memory(
        self,
        upstream_data: dict[str, Any],
        prefix: str | None = None,
    ) -> None:
        """Write seed entries to claude-flow memory under ``seed/<phase>``.

        Seeds upstream context (PRD, requirements, task list, etc.) so that
        every fan-out agent starts from the same grounding without
        re-deriving it from artifact files.

        Parameters
        ----------
        upstream_data:
            Dict of key→value pairs to seed.  Each entry is stored as a
            separate memory entry under ``<prefix>/<key>``.
        prefix:
            Memory key prefix.  Defaults to ``seed/<phase_name>``.
        """
        if prefix is None:
            prefix = self._namespace_mgr.seed_prefix()

        try:
            from orchestrator.claude_flow_bridge import (
                get_claude_flow_mcp_config,
            )
        except ImportError:
            logger.warning(
                "claude_flow_bridge not available; skipping memory seeding"
            )
            return

        # Obtain the claude-flow MCP subprocess config so we can call
        # memory/store directly — logging-only writes are invisible to agents.
        cf_config = get_claude_flow_mcp_config()
        if cf_config is None:
            logger.warning(
                "claude-flow MCP server not configured; skipping memory seeding"
            )
            return

        server_cfg = next(iter(cf_config.values()))

        try:
            from orchestrator.knowledge_preflight import _AsyncMCPClient
        except ImportError:
            logger.warning(
                "_AsyncMCPClient not available; skipping memory seeding"
            )
            return

        written = 0
        try:
            async with _AsyncMCPClient(server_cfg) as client:
                for key, value in upstream_data.items():
                    memory_key = f"{prefix}/{key}"
                    content = value if isinstance(value, str) else json.dumps(value)
                    try:
                        await client.call_tool(
                            "memory/store",
                            {
                                "key": memory_key,
                                "content": content,
                                "category": self.phase_name,
                            },
                        )
                        written += 1
                        logger.info(
                            "seed_memory: wrote %s (%d chars)",
                            memory_key,
                            len(content),
                        )
                        if self.run_logger:
                            self.run_logger.log_event(
                                "fanout_seed_memory",
                                {
                                    "phase": self.phase_name,
                                    "key": memory_key,
                                    "content_length": len(content),
                                },
                            )
                    except Exception:
                        logger.exception(
                            "Failed to seed memory key %s", memory_key
                        )
        except Exception:
            logger.exception(
                "Failed to connect to claude-flow MCP server for memory seeding;"
                " skipping"
            )
            return

        logger.info(
            "Seeded %d entries under prefix '%s' for phase '%s'",
            written,
            prefix,
            self.phase_name,
        )

    # ── Dispatch ─────────────────────────────────────────────────────────

    async def dispatch(
        self,
        agents: list[FanOutAgentSpec],
        merge_fn: Callable[[list[GraphExecutionResult]], Awaitable[Any]],
    ) -> FanOutDispatchResult | None:
        """Build a DAG from agent specs and execute in topological waves.

        Parameters
        ----------
        agents:
            Fully-constructed agent specs with dependency edges.
        merge_fn:
            Async callable that receives the list of per-agent
            :class:`GraphExecutionResult` objects and returns the merged
            phase artifact (e.g. ``architecture.json`` content).

        Returns
        -------
        FanOutDispatchResult | None
            The merged artifact, telemetry, and per-agent results.
            Returns ``None`` when ``speed_mode == turbo`` to signal the
            caller to fall back to the single-agent path.

        Raises
        ------
        ValueError
            If duplicate namespace keys are detected among agents.
        """
        # ── Speed-mode gate ──────────────────────────────────────────────
        if self.config.speed_mode == SpeedMode.TURBO:
            logger.info(
                "speed_mode=turbo — skipping fan-out for phase '%s'",
                self.phase_name,
            )
            return None

        if not agents:
            logger.warning(
                "No agents provided for fan-out phase '%s'", self.phase_name
            )
            return None

        phase_t0 = time.monotonic()

        # ── Register namespaces (raises ValueError on duplicates) ────────
        for agent in agents:
            self._namespace_mgr.register(agent.agent_id, agent.namespace_key)

        # ── Build DAG nodes ──────────────────────────────────────────────
        graph_nodes = [
            GraphNode(
                task_id=agent.agent_id,
                payload=agent,
                depends_on=list(agent.depends_on),
            )
            for agent in agents
        ]

        # ── Wave tracking ────────────────────────────────────────────────
        wave_count = 0

        async def _on_wave_start(
            wave_idx: int, nodes: list[GraphNode]
        ) -> None:
            nonlocal wave_count
            wave_count = wave_idx + 1
            node_ids = [n.task_id for n in nodes]
            logger.info(
                "Phase '%s' wave %d: dispatching %d agents %s",
                self.phase_name,
                wave_idx,
                len(nodes),
                node_ids,
            )
            if self.run_logger:
                self.run_logger.log_event(
                    "fanout_wave_start",
                    {
                        "phase": self.phase_name,
                        "wave": wave_idx,
                        "agent_ids": node_ids,
                    },
                )

        # ── Execute fn: invoke a single agent ────────────────────────────
        async def _execute_agent(node: GraphNode) -> Any:
            spec: FanOutAgentSpec = node.payload
            return await self._invoke_agent(spec)

        # ── Run the DAG ──────────────────────────────────────────────────
        max_concurrency = self.config.max_concurrent_agents or 5
        executor = ParallelGraphExecutor(
            nodes=graph_nodes,
            execute_fn=_execute_agent,
            max_concurrency=max_concurrency,
            on_wave_start=_on_wave_start,
        )

        execution_results = await executor.execute()

        # ── Merge ────────────────────────────────────────────────────────
        merge_t0 = time.monotonic()
        merged_artifact = await merge_fn(execution_results)
        merge_duration_ms = (time.monotonic() - merge_t0) * 1000

        total_phase_duration_ms = (time.monotonic() - phase_t0) * 1000

        # ── Telemetry ────────────────────────────────────────────────────
        per_agent_duration: dict[str, float] = {
            r.task_id: r.duration_ms for r in execution_results
        }
        telemetry = FanOutTelemetry(
            agent_count=len(agents),
            per_agent_duration_ms=per_agent_duration,
            wave_count=wave_count,
            total_phase_duration_ms=total_phase_duration_ms,
            merge_duration_ms=merge_duration_ms,
        )

        logger.info(
            "Phase '%s' fan-out complete: %s",
            self.phase_name,
            telemetry.to_log_dict(),
        )
        if self.run_logger:
            self.run_logger.log_event(
                "fanout_phase_complete",
                {
                    "phase": self.phase_name,
                    **telemetry.to_log_dict(),
                },
            )

        return FanOutDispatchResult(
            artifact=merged_artifact,
            telemetry=telemetry,
            results=execution_results,
        )

    # ── Internal: agent invocation ───────────────────────────────────────

    async def _invoke_agent(self, spec: FanOutAgentSpec) -> Any:
        """Invoke a single fan-out agent with knowledge tools and MCP config.

        Builds the agent's prompt by injecting knowledge context, MCP role
        guidance, and artifact digests, then delegates to
        :func:`orchestrator.agents.invoke_agent`.
        """
        # Build enriched prompt with knowledge + MCP guidance
        enriched_prompt = self._build_agent_prompt(spec)

        # Build MCP servers config with ai-code-knowledge tools
        mcp_servers = self._build_mcp_servers(spec)

        invocation = AgentInvocation(
            agent_name=self._agent_name_for_role(spec.role),
            prompt=enriched_prompt,
            model=spec.model,
            max_turns=40,
            workspace_dir=str(self.workspace),
            project_root=str(self.workspace.parent)
            if self.workspace.parent != self.workspace
            else str(self.workspace),
            mcp_servers=mcp_servers,
        )

        logger.info(
            "Invoking fan-out agent '%s' (role=%s, model=%s, namespace=%s)",
            spec.agent_id,
            spec.role,
            spec.model.value,
            spec.namespace_key,
        )

        result = await invoke_agent(invocation)

        if not result.success:
            raise RuntimeError(
                f"Fan-out agent '{spec.agent_id}' failed: {result.error}"
            )

        return result

    def _build_agent_prompt(self, spec: FanOutAgentSpec) -> str:
        """Build the enriched prompt for a fan-out agent.

        Injects:
        - Knowledge context (codebase brief + MCP tool instructions)
        - MCP role guidance (role-specific tool workflows)
        - Artifact digests (condensed upstream artifact summaries)
        - Namespace instructions for memory writes
        """
        sections: list[str] = [spec.prompt]

        # Inject knowledge context
        try:
            from orchestrator.phases import _inject_knowledge_context

            knowledge_section = _inject_knowledge_context(self.config)
            if knowledge_section:
                sections.append(knowledge_section)
        except ImportError:
            logger.debug("Could not import _inject_knowledge_context")

        # Inject MCP role guidance
        try:
            from orchestrator.phases import _inject_mcp_role_guidance

            mcp_guidance = _inject_mcp_role_guidance(self.config, spec.role)
            if mcp_guidance:
                sections.append(mcp_guidance)
        except ImportError:
            logger.debug("Could not import _inject_mcp_role_guidance")

        # Inject artifact digests
        try:
            from orchestrator.phases import _inject_artifact_digests

            artifact_section = _inject_artifact_digests(
                self.workspace, [], self.config
            )
            if artifact_section:
                sections.append(artifact_section)
        except ImportError:
            logger.debug("Could not import _inject_artifact_digests")

        # Add namespace instructions
        namespace_section = (
            f"\n\n## Memory Namespace\n\n"
            f"You are agent `{spec.agent_id}` in the `{self.phase_name}` phase.\n"
            f"Write all memory entries under the namespace key: `{spec.namespace_key}`\n"
            f"Use `memory_store` with category tags including your namespace key.\n"
            f"Read from any namespace using `memory_search`.\n"
        )
        sections.append(namespace_section)

        return "\n".join(sections)

    def _build_mcp_servers(self, spec: FanOutAgentSpec) -> dict[str, Any] | None:
        """Build MCP server config ensuring ai-code-knowledge tools are available.

        Merges knowledge MCP config with claude-flow MCP config so the agent
        has access to both codebase exploration and cross-agent memory tools.
        """
        servers: dict[str, Any] = {}

        # Add ai-code-knowledge MCP server
        try:
            from orchestrator.knowledge import get_mcp_server_config

            kc = self.config.knowledge_context
            if kc and kc.mcp_configured:
                aicoder_path = getattr(self.config.knowledge, "aicoder_path", "")
                knowledge_config = get_mcp_server_config(
                    aicoder_path or "",
                    Path(self.config.workspace_root or "."),
                )
                if knowledge_config:
                    servers.update(knowledge_config)
        except ImportError as exc:
            logger.debug("Could not import knowledge MCP module: %s", exc)
        except (AttributeError, TypeError) as exc:
            logger.warning(
                "MCP knowledge config misconfiguration (%s): %s",
                type(exc).__name__,
                exc,
            )
        except Exception as exc:
            logger.warning(
                "Unexpected error configuring knowledge MCP: %s", exc
            )

        # Add claude-flow MCP server
        try:
            from orchestrator.claude_flow_bridge import get_claude_flow_mcp_config

            if self.config.claude_flow.enabled:
                cf_config = get_claude_flow_mcp_config()
                if cf_config:
                    servers.update(cf_config)
        except ImportError as exc:
            logger.debug("Could not import claude_flow_bridge: %s", exc)
        except Exception as exc:
            logger.warning(
                "Unexpected error configuring claude-flow MCP: %s", exc
            )

        return servers if servers else None

    @staticmethod
    def _agent_name_for_role(role: str) -> str:
        """Map a role string to an agent file stem.

        Agent files live under ``.claude/agents/<name>.md``.  The role string
        is used directly as the agent name, matching the existing convention
        in ``get_role_agent_file()``.
        """
        return role
