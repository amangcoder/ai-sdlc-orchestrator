"""Knowledge readiness preflight check for the orchestrator pipeline.

Calls ``mcp__ai-code-knowledge__health_check`` at pipeline initialisation to
verify the knowledge base is ready.  If the readiness score falls below the
configured threshold, this module automatically triggers a rebuild and blocks
until it completes.

Designed to run **before** the first pipeline phase, from the orchestrator cwd
(no worktree), so the MCP server shares the same ``.knowledge/`` directory that
agents will use during the run.

Note: Fan-out phases intentionally run from the orchestrator cwd (no worktree)
so they share ``./.claude-flow/memory.db``.  The separate problem of
worktree-isolated engineers not sharing claude-flow memory is out of scope for
this change — track as a follow-up.

Usage::

    from orchestrator.knowledge_preflight import run_knowledge_preflight

    result = await run_knowledge_preflight(config, threshold=0.6)
    if result.rebuilt:
        logger.info("Knowledge base was stale and has been rebuilt",
                    duration_ms=result.rebuild_duration_ms)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from orchestrator.knowledge import get_mcp_server_config
from orchestrator.models import OrchestratorConfig

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Timeouts
# ---------------------------------------------------------------------------

_HEALTH_CHECK_TIMEOUT: float = 15.0
_MCP_INITIALIZE_TIMEOUT: float = 10.0
_MCP_STARTUP_SLEEP: float = 0.3  # let the JS event loop start

# ---------------------------------------------------------------------------
# Score parsing
# ---------------------------------------------------------------------------

# Matches "Readiness Score:  94/100" (the canonical health_check format)
_SCORE_RE = re.compile(
    r"Readiness\s+Score\s*:\s+(\d+(?:\.\d+)?)\s*/\s*100",
    re.IGNORECASE,
)
# Generic fallback: "score: 0.94" or "readiness: 0.94"
_SCORE_FALLBACK_RE = re.compile(
    r"(?:readiness|score)\s*[:/=]\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def _parse_health_score(text: str) -> float:
    """Parse the readiness score from a ``health_check`` response.

    Handles:
    - ``"Readiness Score:  94/100"`` → ``0.94``  (canonical format)
    - JSON ``{"score": 0.94}`` or ``{"score": 94}``
    - Generic ``"score: 0.94"`` / ``"readiness: 70"`` patterns

    If no score can be extracted, returns ``1.0`` (assume healthy) to avoid
    spurious rebuilds on unexpected response formats.

    Args:
        text: Text content returned by the MCP ``health_check`` tool call.

    Returns:
        Normalised score in the ``[0.0, 1.0]`` range.
    """
    # --- Attempt JSON parse first ---
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            # Use explicit None checks so that score=0 (completely unbuilt index)
            # is handled correctly — Python's `or` treats 0 as falsy and would
            # silently skip it, causing run_knowledge_preflight to return 1.0
            # and bypass the rebuild that a zero score should trigger.
            raw = next(
                (
                    data[k]
                    for k in ("score", "readiness", "readiness_score")
                    if k in data and data[k] is not None
                ),
                None,
            )
            if raw is not None:
                val = float(raw)
                # Normalise 0–100 → 0.0–1.0 when value is outside [0, 1]
                return val / 100.0 if val > 1.0 else val
    except (json.JSONDecodeError, ValueError, TypeError):
        pass

    # --- Canonical text pattern: "Readiness Score:  94/100" ---
    m = _SCORE_RE.search(text)
    if m:
        return float(m.group(1)) / 100.0

    # --- Generic fallback ---
    m2 = _SCORE_FALLBACK_RE.search(text)
    if m2:
        val = float(m2.group(1))
        return val / 100.0 if val > 1.0 else val

    # Cannot parse — assume healthy to avoid unnecessary rebuilds
    logger.warning(
        "knowledge_preflight.score_parse_failed",
        text_preview=text[:200] if text else "",
    )
    return 1.0


# ---------------------------------------------------------------------------
# Lightweight async MCP client
# ---------------------------------------------------------------------------


class _AsyncMCPClient:
    """Thin async MCP client for calling ``ai-code-knowledge`` tools.

    Communicates via JSON-RPC 2.0 over subprocess stdio (newline-delimited).
    Supports use as an async context manager::

        async with _AsyncMCPClient(server_cfg) as client:
            text = await client.call_tool("health_check", {})
    """

    def __init__(self, server_config: dict[str, Any]) -> None:
        self._config = server_config
        self._proc: asyncio.subprocess.Process | None = None
        self._req_id: int = 0

    # -- lifecycle -----------------------------------------------------------

    async def __aenter__(self) -> "_AsyncMCPClient":
        await self.start()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        """Spawn the MCP server subprocess and perform the MCP handshake."""
        import os as _os

        env = {**_os.environ, **self._config.get("env", {})}
        command: str = self._config["command"]
        args: list[str] = self._config.get("args", [])

        self._proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
        )

        # Poll with exponential back-off until the MCP server is ready.
        # A fixed sleep is fragile on heavily-loaded CI runners; this approach
        # succeeds quickly on fast machines and retries on slow ones.
        _startup_backoff = [0.1, 0.3, 1.0]
        last_exc: Exception | None = None
        for attempt_delay in _startup_backoff:
            await asyncio.sleep(attempt_delay)
            if self._proc.returncode is not None:
                raise RuntimeError(
                    f"MCP server exited immediately (exit code {self._proc.returncode})"
                )
            try:
                await self._initialize()
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                logger.debug(
                    "MCP server not ready yet (attempt delay=%.1fs): %s",
                    attempt_delay,
                    exc,
                )
        if last_exc is not None:
            raise RuntimeError(
                f"MCP server failed to initialize after {len(_startup_backoff)} "
                f"attempts: {last_exc}"
            )

    async def stop(self) -> None:
        """Terminate the MCP server subprocess gracefully."""
        if self._proc is None:
            return
        if self._proc.returncode is not None:
            return  # already dead
        with contextlib.suppress(Exception):
            self._proc.terminate()
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(self._proc.wait(), timeout=3.0)

    # -- low-level JSON-RPC ---------------------------------------------------

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _send(self, message: dict[str, Any]) -> None:
        if not (self._proc and self._proc.stdin):
            raise RuntimeError("MCP client not started — call start() first")
        line = json.dumps(message) + "\n"
        self._proc.stdin.write(line.encode())
        await self._proc.stdin.drain()

    async def _recv_for_id(self, req_id: int, timeout: float) -> dict[str, Any]:
        """Read stdout lines until a JSON-RPC response matching *req_id* arrives.

        Skips notifications (messages without an ``id`` or with a mismatched
        one) so sequential calls work correctly even if the server emits
        unsolicited messages.
        """
        if not (self._proc and self._proc.stdout):
            raise RuntimeError("MCP client not started — call start() first")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(
                    f"No MCP response for request id={req_id} within {timeout}s"
                )
            line_bytes = await asyncio.wait_for(
                self._proc.stdout.readline(),
                timeout=remaining,
            )
            if not line_bytes:
                raise RuntimeError("MCP server closed stdout unexpectedly")
            line = line_bytes.decode().strip()
            if not line:
                continue
            try:
                msg: dict[str, Any] = json.loads(line)
            except json.JSONDecodeError:
                continue  # skip malformed lines
            # Only accept responses whose id matches ours
            if msg.get("id") == req_id:
                return msg
            # Otherwise it is a notification or belongs to a different request

    # -- MCP protocol helpers -------------------------------------------------

    async def _initialize(self) -> None:
        """Perform the MCP capability-negotiation handshake."""
        req_id = self._next_id()
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {
                        "name": "orchestrator-knowledge-preflight",
                        "version": "1.0.0",
                    },
                },
            }
        )
        resp = await self._recv_for_id(req_id, timeout=_MCP_INITIALIZE_TIMEOUT)
        if "error" in resp:
            raise RuntimeError(f"MCP initialize failed: {resp['error']}")
        # Send initialized notification — no response expected
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/initialized",
                "params": {},
            }
        )

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        timeout: float = 30.0,
    ) -> str:
        """Call a named MCP tool and return the text content of its response.

        Args:
            name: Tool name (e.g. ``"health_check"``).
            arguments: Tool arguments dict.
            timeout: Seconds to wait for the response.

        Returns:
            The ``text`` field of the first content item, or ``""`` if absent.

        Raises:
            RuntimeError: If the server returns a JSON-RPC error.
            asyncio.TimeoutError: If the response does not arrive in time.
        """
        req_id = self._next_id()
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        resp = await self._recv_for_id(req_id, timeout=timeout)
        if "error" in resp:
            raise RuntimeError(
                f"MCP tool call '{name}' returned error: {resp['error']}"
            )
        # Defensive handling: result or content may be absent / malformed
        result = resp.get("result")
        if result is None or not isinstance(result, dict):
            return ""
        content = result.get("content", [])
        if not isinstance(content, list) or not content:
            return ""
        item = content[0]
        if isinstance(item, dict):
            return item.get("text", "")
        # Non-dict item (unexpected format) — coerce to string rather than crash
        return str(item) if item is not None else ""


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass
class KnowledgePreflightResult:
    """Result from the knowledge readiness preflight check.

    Attributes:
        score: Normalised readiness score returned by ``health_check`` (0.0–1.0).
            ``0.0`` when the check was skipped or the MCP server was unavailable.
        threshold: The threshold used for the comparison.
        rebuilt: ``True`` when ``rebuild_knowledge`` was triggered and completed.
        rebuild_duration_ms: Wall-clock milliseconds spent in the rebuild call.
            ``None`` when ``rebuilt`` is ``False``.
        skipped: ``True`` when the preflight was skipped (``skip=True`` or MCP
            server unavailable).
    """

    score: float
    threshold: float
    rebuilt: bool
    rebuild_duration_ms: float | None
    skipped: bool


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def run_knowledge_preflight(
    config: OrchestratorConfig,
    threshold: float = 0.6,
    skip: bool = False,
    *,
    _project_root: Path | None = None,  # override for testing
) -> KnowledgePreflightResult:
    """Run the knowledge readiness preflight check.

    Calls ``mcp__ai-code-knowledge__health_check`` to obtain a readiness score.
    If the score is below *threshold*, ``mcp__ai-code-knowledge__rebuild_knowledge``
    is called and this coroutine blocks until the rebuild completes.

    All decisions are emitted as structured log events via *structlog* so that
    operators can trace what happened (``decision`` field is one of
    ``"skipped"``, ``"passed"``, ``"triggered_rebuild"``).

    Args:
        config: Full orchestrator configuration.  ``config.knowledge`` is used
            to locate the AICoder MCP server binary.
        threshold: Minimum acceptable readiness score in the ``[0.0, 1.0]``
            range.  Scores below this trigger a rebuild.  Default is ``0.6``
            (60 / 100).
        skip: When ``True``, the preflight is bypassed entirely — no
            ``health_check`` call is made and the result has ``skipped=True``.

    Returns:
        A :class:`KnowledgePreflightResult` describing what happened.
    """
    if skip:
        logger.info(
            "knowledge_preflight.decision",
            decision="skipped",
            score=None,
            threshold=threshold,
            rebuild_duration_ms=None,
        )
        return KnowledgePreflightResult(
            score=0.0,
            threshold=threshold,
            rebuilt=False,
            rebuild_duration_ms=None,
            skipped=True,
        )

    # Resolve project root — fall back to cwd, matching OrchestratorEngine
    project_root = _project_root or Path.cwd()

    # Locate the AICoder MCP server using the knowledge config
    mcp_config = get_mcp_server_config(
        config.knowledge.aicoder_path,
        project_root,
    )

    if mcp_config is None:
        logger.warning(
            "knowledge_preflight.mcp_unavailable",
            decision="skipped",
            reason="AICoder MCP server binary not found — skipping preflight",
            threshold=threshold,
        )
        return KnowledgePreflightResult(
            score=0.0,
            threshold=threshold,
            rebuilt=False,
            rebuild_duration_ms=None,
            skipped=True,
        )

    # There is exactly one entry in the dict (keyed by MCP_SERVER_KEY)
    server_cfg = next(iter(mcp_config.values()))

    # Allow extra headroom beyond the configured build timeout for rebuilds.
    rebuild_timeout = float(config.knowledge.build_timeout_seconds) + 60.0

    try:
        async with _AsyncMCPClient(server_cfg) as client:
            # --- health_check -----------------------------------------------
            try:
                health_text = await client.call_tool(
                    "health_check",
                    {},
                    timeout=_HEALTH_CHECK_TIMEOUT,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "knowledge_preflight.health_check_timeout",
                    decision="skipped",
                    reason="health_check timed out — skipping preflight",
                    threshold=threshold,
                    timeout_s=_HEALTH_CHECK_TIMEOUT,
                )
                return KnowledgePreflightResult(
                    score=0.0,
                    threshold=threshold,
                    rebuilt=False,
                    rebuild_duration_ms=None,
                    skipped=True,
                )
            except (RuntimeError, OSError) as exc:
                logger.warning(
                    "knowledge_preflight.health_check_failed",
                    decision="skipped",
                    reason="health_check call failed — skipping preflight",
                    error=str(exc),
                    threshold=threshold,
                )
                return KnowledgePreflightResult(
                    score=0.0,
                    threshold=threshold,
                    rebuilt=False,
                    rebuild_duration_ms=None,
                    skipped=True,
                )

            score = _parse_health_score(health_text)

            logger.info(
                "knowledge_preflight.health_check",
                score=score,
                threshold=threshold,
                raw_response_preview=health_text[:300] if health_text else "",
            )

            if score >= threshold:
                logger.info(
                    "knowledge_preflight.decision",
                    decision="passed",
                    score=score,
                    threshold=threshold,
                    rebuilt=False,
                    rebuild_duration_ms=None,
                    skipped=False,
                )
                return KnowledgePreflightResult(
                    score=score,
                    threshold=threshold,
                    rebuilt=False,
                    rebuild_duration_ms=None,
                    skipped=False,
                )

            # --- score below threshold → trigger rebuild --------------------
            logger.info(
                "knowledge_preflight.decision",
                decision="triggered_rebuild",
                score=score,
                threshold=threshold,
                rebuilt=False,
                rebuild_duration_ms=None,
                skipped=False,
            )

            try:
                t0 = time.monotonic()
                await client.call_tool(
                    "rebuild_knowledge",
                    {},
                    timeout=rebuild_timeout,
                )
                rebuild_duration_ms = (time.monotonic() - t0) * 1000.0
            except asyncio.TimeoutError:
                logger.warning(
                    "knowledge_preflight.rebuild_timeout",
                    decision="skipped",
                    reason=(
                        f"rebuild_knowledge timed out after {rebuild_timeout:.0f}s"
                        " — continuing with stale index"
                    ),
                    score=score,
                    threshold=threshold,
                    timeout_s=rebuild_timeout,
                )
                return KnowledgePreflightResult(
                    score=score,
                    threshold=threshold,
                    rebuilt=False,
                    rebuild_duration_ms=None,
                    skipped=True,
                )
            except (RuntimeError, OSError) as exc:
                logger.warning(
                    "knowledge_preflight.rebuild_failed",
                    decision="skipped",
                    reason="rebuild_knowledge call failed — continuing with stale index",
                    error=str(exc),
                    score=score,
                    threshold=threshold,
                )
                return KnowledgePreflightResult(
                    score=score,
                    threshold=threshold,
                    rebuilt=False,
                    rebuild_duration_ms=None,
                    skipped=True,
                )

            logger.info(
                "knowledge_preflight.rebuild_complete",
                decision="triggered_rebuild",
                score=score,
                threshold=threshold,
                rebuilt=True,
                rebuild_duration_ms=rebuild_duration_ms,
                skipped=False,
            )
            return KnowledgePreflightResult(
                score=score,
                threshold=threshold,
                rebuilt=True,
                rebuild_duration_ms=rebuild_duration_ms,
                skipped=False,
            )

    except (RuntimeError, OSError) as exc:
        # MCP server failed to start or crashed before health_check could run.
        logger.warning(
            "knowledge_preflight.mcp_startup_failed",
            decision="skipped",
            reason="MCP server could not be started — skipping preflight",
            error=str(exc),
            threshold=threshold,
        )
        return KnowledgePreflightResult(
            score=0.0,
            threshold=threshold,
            rebuilt=False,
            rebuild_duration_ms=None,
            skipped=True,
        )
    except Exception as exc:  # pragma: no cover — safety net
        logger.warning(
            "knowledge_preflight.unexpected_error",
            decision="skipped",
            reason="Unexpected error during preflight — skipping",
            error=str(exc),
            threshold=threshold,
        )
        return KnowledgePreflightResult(
            score=0.0,
            threshold=threshold,
            rebuilt=False,
            rebuild_duration_ms=None,
            skipped=True,
        )
