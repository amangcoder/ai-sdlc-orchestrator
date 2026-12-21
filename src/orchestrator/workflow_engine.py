"""Workflow engine — executes workflow steps with task management, gates, and failure handling."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchestrator.agents import AgentInvocation, AgentResult, invoke_agent, invoke_agents_parallel
from orchestrator.graphify import build_graphify
from orchestrator.knowledge import build_knowledge, synthesize_brief, update_cumulative_context
from orchestrator.knowledge_watcher import KnowledgeWatcher
from orchestrator.models import (
    AgentRole,
    Complexity,
    ModelTier,
    OrchestratorConfig,
    ParallelFixerRoundRecord,
    PhaseState,
    PhaseStatus,
    QAVerdict,
    ResearchCache,
    ReviewVerdict,
    RunState,
    SecurityVerdict,
    SpawnRecord,
    TaskStatus,
    WorkflowDefinition,
    WorkflowStepDefinition,
    WorkflowTaskState,
    normalize_verdict,
)
from orchestrator.fixer import cluster_issues, dispatch_parallel_fixers
from orchestrator.model_routing import RoutingMode
from orchestrator.research_cache import (
    cleanup_research_mcp_config,
    extract_research_from_artifact,
    save_entry,
)
from orchestrator.observability import RunLogger
from orchestrator.progress import ProgressTracker
from orchestrator.roles import get_role, role_to_legacy_agent_name, validate_role_access
from orchestrator.validation import _fix_invalid_json_escapes, validate_artifact_file

logger = logging.getLogger(__name__)

# Ordered from cheapest to most capable — used for one-tier downgrade.
_MODEL_TIER_ORDER: list[ModelTier] = [ModelTier.HAIKU, ModelTier.SONNET, ModelTier.OPUS]


def _downgrade_model_tier(model: ModelTier) -> ModelTier:
    """Return the next cheaper model tier, or the same tier if already at the floor."""
    idx = _MODEL_TIER_ORDER.index(model) if model in _MODEL_TIER_ORDER else -1
    return _MODEL_TIER_ORDER[max(0, idx - 1)]


# ---------------------------------------------------------------------------
# ArtifactCache - Phase-scoped in-memory cache for artifact files
# ---------------------------------------------------------------------------

class ArtifactCache:
    """In-memory cache for artifact JSON files with phase-scoped lifetime.

    Loads artifact files once at phase start and reuses them across all tasks,
    eliminating redundant disk reads (60+ per phase with 20 tasks × 3 artifacts).

    Performance impact: ~60-300ms savings per phase (redundant I/O eliminated).
    """

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.artifacts_dir = workspace / "artifacts"
        self._cache: dict[str, dict[str, Any]] = {}
        self._load_times: dict[str, float] = {}

    def load_artifact(self, artifact_name: str) -> dict[str, Any] | None:
        """Load an artifact from cache or disk (cache miss → load and store).

        Returns None if the artifact file does not exist or is invalid JSON.
        """
        if artifact_name in self._cache:
            return self._cache[artifact_name]

        artifact_path = self.artifacts_dir / f"{artifact_name}.json"
        if not artifact_path.exists():
            return None

        try:
            start = time.time()
            data = json.loads(artifact_path.read_text())
            self._cache[artifact_name] = data
            self._load_times[artifact_name] = time.time() - start
            return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"Failed to load artifact '{artifact_name}': {e}")
            return None

    def get(self, artifact_name: str) -> dict[str, Any] | None:
        """Get artifact from cache (does not load from disk)."""
        return self._cache.get(artifact_name)

    def clear(self):
        """Clear the cache (typically called at phase/step end)."""
        self._cache.clear()
        self._load_times.clear()

    def stats(self) -> dict[str, Any]:
        """Return cache statistics for logging."""
        total_time = sum(self._load_times.values())
        return {
            "artifacts_cached": len(self._cache),
            "load_time_ms": round(total_time * 1000, 2),
            "times_per_artifact": {k: round(v * 1000, 2) for k, v in self._load_times.items()},
        }


# Roles that count as "implementation" roles for task loading.
# Tasks with these assigned_role values are loaded from tasks.json
# and dispatched to specialist agents during the Implementation step.
_IMPLEMENTATION_ROLES = frozenset({
    "engineer", "frontend_engineer", "backend_engineer",
    "database_engineer", "caching_performance_engineer",
    "automation_engineer", "devops_engineer", "observability_engineer",
    "documentation_engineer",
    # Specialist implementation roles
    "api_contract_designer", "migration_engineer", "ux_specifier", "designer",
    "release_engineer", "integration_test_engineer",
    "accessibility_auditor",
    # QA roles (tests are implementation work)
    "qa_engineer", "qa_planner", "qa_executor",
    # Cloud/infra specialists
    "cicd_specialist", "aws_specialist", "azure_specialist",
    "gcp_specialist", "runpod_specialist",
    # Security implementation
    "security_engineer",
    # MCP & integration specialists
    "mcp_server_engineer", "mcp_integration_test_engineer",
    "chatbot_engineer", "social_media_integration_engineer",
})

# Maps assigned_role strings from tasks.json to AgentRole enums
_ROLE_STRING_TO_ENUM: dict[str, AgentRole] = {
    # Legacy alias — "engineer" in old tasks.json maps to backend_engineer
    "engineer": AgentRole.BACKEND_ENGINEER,
    # Auto-map every AgentRole.value to its enum (covers all 40 roles)
    **{role.value: role for role in AgentRole},
}


# ---------------------------------------------------------------------------
# Artifact rescue helpers (module-level, stateless)
# ---------------------------------------------------------------------------

def _parse_json_blocks(text: str) -> list[str]:
    """Extract JSON blocks from agent output text.

    Handles:
    - Fenced markdown blocks: ```json ... ```
    - Raw top-level JSON objects (balanced braces)
    """
    blocks: list[str] = []

    # 1. Fenced ```json ... ``` blocks
    for match in re.finditer(r"```(?:json)?\s*\n(.*?)\n\s*```", text, re.DOTALL):
        candidate = match.group(1).strip()
        if candidate.startswith("{"):
            blocks.append(candidate)

    # 2. If no fenced blocks, try raw balanced-brace extraction
    if not blocks:
        depth = 0
        start = None
        for i, ch in enumerate(text):
            if ch == "{":
                if depth == 0:
                    start = i
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and start is not None:
                    candidate = text[start : i + 1]
                    # Skip tiny objects (not real artifacts)
                    if len(candidate) > 100:
                        blocks.append(candidate)
                    start = None

    return blocks


# Manual signature overrides for artifacts that need custom key hints
# beyond what schemas provide.
_MANUAL_SIGNATURE_OVERRIDES: dict[str, set[str]] = {
    "ux_specification": {"screens", "user_flows", "design_tokens"},
    "competitor_analysis": {"competitors", "comparison", "market_position"},
    "user_psychology": {"personas", "user_needs", "behavioral_patterns"},
    "user_psychology_research": {"personas", "user_needs", "behavioral_patterns"},
    "security_review": {"vulnerabilities", "risk_assessment", "recommendations"},
}


def _build_artifact_signatures() -> dict[str, set[str]]:
    """Build artifact signatures from JSON schema 'required' fields.

    Falls back to all 'properties' keys when 'required' is absent.
    Manual overrides are merged on top for edge cases.
    """
    signatures: dict[str, set[str]] = {}
    schemas_dir = Path(__file__).resolve().parents[1] / "schemas"
    if schemas_dir.is_dir():
        for schema_file in schemas_dir.glob("*.schema.json"):
            artifact_name = schema_file.stem.replace(".schema", "")
            try:
                schema = json.loads(schema_file.read_text())
                required = set(schema.get("required", []))
                properties = set(schema.get("properties", {}).keys())
                signatures[artifact_name] = required or properties
            except (json.JSONDecodeError, OSError):
                pass
    signatures.update(_MANUAL_SIGNATURE_OVERRIDES)
    return signatures


_ARTIFACT_SIGNATURES: dict[str, set[str]] = _build_artifact_signatures()


def _normalize_key(key: str) -> str:
    """Normalize a JSON key to snake_case for signature matching."""
    key = key.replace("-", "_")
    s1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", key)
    return re.sub(r"([a-z\d])([A-Z])", r"\1_\2", s1).lower()


def _match_json_to_artifact(data: dict, candidates: list[str]) -> str | None:
    """Match a parsed JSON dict to one of the candidate artifact names.

    Uses field-signature heuristics with key normalization (so camelCase
    keys can match snake_case signatures), then falls back to a
    single-candidate match.
    """
    # Normalize incoming keys to snake_case for comparison
    keys = {_normalize_key(k) for k in data.keys()}

    best_match: str | None = None
    best_score = 0

    for candidate in candidates:
        sig = _ARTIFACT_SIGNATURES.get(candidate, set())
        if sig:
            overlap = len(keys & sig)
            if overlap > best_score:
                best_score = overlap
                best_match = candidate

    # If no signature matched but only one candidate, just use it
    if best_match is None and len(candidates) == 1:
        best_match = candidates[0]

    return best_match


# Standalone rescue functions — usable from both WorkflowEngine and legacy engine.


def _normalize_artifact_stem(name: str) -> str:
    """Normalize artifact filename stem for fuzzy matching.

    Strips separators and lowercases so that 'benchmark_report', 'benchmark-report',
    'benchmarkReport', and 'BenchmarkReport' all normalize to 'benchmarkreport'.
    """
    return name.lower().replace("-", "").replace("_", "").replace(" ", "")


def _rescue_misplaced_artifacts(
    missing: list[str], workspace: Path, project_root: Path | None = None,
) -> list[str]:
    """Search for artifacts written to wrong paths and move them.

    Uses two-pass matching:
    1. Exact filename match in common wrong directories
    2. Fuzzy match — normalizes stems to catch kebab-case, camelCase, etc.
    """
    artifacts_dir = workspace / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    rescued: list[str] = []
    search_roots = [workspace, project_root, workspace / "workspace"]

    for artifact_name in list(missing):
        filename = f"{artifact_name}.json"
        canonical = artifacts_dir / filename
        if canonical.exists():
            continue

        found = False
        # Pass 1: exact filename match (fast path)
        for root in search_roots:
            if not root or not root.exists():
                continue
            candidate = root / filename
            if candidate.exists() and candidate != canonical:
                try:
                    candidate.rename(canonical)
                    logger.info(f"Rescued misplaced artifact '{artifact_name}': {candidate} → {canonical}")
                    rescued.append(artifact_name)
                    found = True
                    break
                except OSError:
                    pass
            for depth_glob in [f"*/{filename}", f"*/*/{filename}"]:
                for match in root.glob(depth_glob):
                    if match != canonical and match.is_file():
                        try:
                            match.rename(canonical)
                            logger.info(f"Rescued misplaced artifact '{artifact_name}': {match} → {canonical}")
                            rescued.append(artifact_name)
                            found = True
                            break
                        except OSError:
                            pass
                if found:
                    break
            if found:
                break

        if found:
            continue

        # Pass 2: fuzzy filename match — normalize stems to catch naming variants
        expected_stem = _normalize_artifact_stem(artifact_name)
        for root in search_roots:
            if not root or not root.exists():
                continue
            for json_file in root.rglob("*.json"):
                if json_file == canonical or not json_file.is_file():
                    continue
                if _normalize_artifact_stem(json_file.stem) == expected_stem:
                    try:
                        json_file.rename(canonical)
                        logger.info(
                            f"Fuzzy-rescued artifact '{artifact_name}': "
                            f"found as '{json_file.name}' at {json_file.parent} → {canonical}"
                        )
                        rescued.append(artifact_name)
                        found = True
                        break
                    except OSError:
                        pass
            if found:
                break

    return rescued


def _rescue_artifacts_from_output(
    output: str, missing: list[str], workspace: Path,
) -> list[str]:
    """Extract artifact JSON from agent output text and write to disk.

    Returns artifact names that were rescued.
    """
    if not output or not missing:
        return []
    artifacts_dir = workspace / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    json_blocks = _parse_json_blocks(output)
    if not json_blocks:
        return []

    rescued: list[str] = []
    remaining = list(missing)

    for block in sorted(json_blocks, key=len, reverse=True):
        if not remaining:
            break
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            # Try fixing invalid escape sequences before giving up
            try:
                data = json.loads(_fix_invalid_json_escapes(block))
            except json.JSONDecodeError:
                continue
        if not isinstance(data, dict):
            continue
        match = _match_json_to_artifact(data, remaining)
        if match:
            artifact_path = artifacts_dir / f"{match}.json"
            try:
                artifact_path.write_text(json.dumps(data, indent=2))
                logger.info(f"Rescued artifact '{match}' from agent output ({len(block)} bytes)")
                rescued.append(match)
                remaining.remove(match)
            except OSError as e:
                logger.warning(f"Failed to write rescued artifact '{match}': {e}")
    return rescued


def _has_structural_errors(invalid_artifacts: dict[str, list[str]]) -> bool:
    """Return True if any artifact has a top-level required-field error.

    These errors mean the entire document structure is wrong — a repair agent
    working with truncated content cannot fix them. Fast-path to full re-execution.

    Matches messages like:
      "Schema: 'flows' is a required property"
      "Model: Field required (at flows)"
    """
    for errors in invalid_artifacts.values():
        for err in errors:
            # jsonschema: "Schema: 'X' is a required property" (no path = top-level)
            if re.search(r"Schema: '.+' is a required property$", err):
                return True
            # pydantic: "Model: Field required (at X)" — single-segment path = top-level
            m = re.match(r"Model: Field required \(at ([^.]+)\)$", err)
            if m:
                return True
    return False


def _extract_missing_fields(invalid_artifacts: dict[str, list[str]]) -> dict[str, list[str]]:
    """Extract missing top-level field names from structural schema error messages.

    Returns {artifact_name: [field_name, ...]} for artifacts with structural errors.
    """
    missing: dict[str, list[str]] = {}
    for artifact_name, errors in invalid_artifacts.items():
        fields: list[str] = []
        for err in errors:
            m = re.search(r"Schema: '(.+)' is a required property$", err)
            if m:
                field = m.group(1)
                if field not in fields:
                    fields.append(field)
                continue
            m = re.match(r"Model: Field required \(at ([^.]+)\)$", err)
            if m:
                field = m.group(1)
                if field not in fields:
                    fields.append(field)
        if fields:
            missing[artifact_name] = fields
    return missing


# ---------------------------------------------------------------------------
# Phase 3 optimization: Fine-grained dynamic task scheduling
# ---------------------------------------------------------------------------

class TaskReadinessTracker:
    """Track task completion status for dynamic dependency-based scheduling.

    Instead of processing tasks in fixed waves, this tracker enables tasks
    to start as soon as their dependencies complete, reducing idle time.

    Phase 3 optimization: Saves 10-150 seconds per pipeline by eliminating
    wave barriers for independent tasks.
    """

    def __init__(self, tasks: list[WorkflowTaskState]):
        """Initialize tracker with the full task list.

        External dependencies (task IDs referenced but not in this step's task
        set) are pre-populated as completed.  These come from prior steps that
        already finished — the workflow engine only advances to this step after
        all predecessors complete, so treating them as satisfied is correct.
        """
        self.tasks_by_id = {t.task_id: t for t in tasks}
        task_ids = set(self.tasks_by_id.keys())

        # Identify cross-step dependencies and treat them as already satisfied
        external_deps: set[str] = set()
        for t in tasks:
            for dep_id in t.dependencies:
                if dep_id not in task_ids:
                    external_deps.add(dep_id)

        if external_deps:
            logger.info(
                f"TaskReadinessTracker: {len(external_deps)} external dependency(ies) "
                f"pre-satisfied from prior steps: {sorted(external_deps)}"
            )

        self.completed: set[str] = external_deps
        self.in_progress: set[str] = set()
        self.pending: set[str] = set()
        for t in tasks:
            if t.status == TaskStatus.COMPLETED:
                self.completed.add(t.task_id)
            elif t.status == TaskStatus.IN_PROGRESS:
                # Reset in-progress tasks to pending on recovery (they didn't finish)
                self.pending.add(t.task_id)
            else:
                self.pending.add(t.task_id)

    def is_ready(self, task: WorkflowTaskState) -> bool:
        """Check if all dependencies of a task are completed."""
        return all(dep_id in self.completed for dep_id in task.dependencies)

    def get_ready_tasks(self) -> list[WorkflowTaskState]:
        """Return all tasks whose dependencies are satisfied and not yet started."""
        ready = []
        for task_id in self.pending:
            task = self.tasks_by_id[task_id]
            if self.is_ready(task):
                ready.append(task)
        return ready

    def mark_started(self, task_id: str) -> None:
        """Mark a task as in-progress."""
        if task_id in self.pending:
            self.pending.discard(task_id)
            self.in_progress.add(task_id)

    def mark_completed(self, task_id: str) -> None:
        """Mark a task as completed."""
        self.pending.discard(task_id)
        self.in_progress.discard(task_id)
        self.completed.add(task_id)

    def has_pending(self) -> bool:
        """Check if there are any pending or in-progress tasks."""
        return bool(self.pending or self.in_progress)

    def mark_failed(self, task_id: str, blocking_deps: set[str]) -> None:
        """Mark a task as failed and update downstream task statuses.

        Cascades failure to all tasks that directly depend on the failed task.
        Blocked tasks are removed from pending so has_pending() exits cleanly
        instead of triggering a false deadlock detection.
        """
        if task_id in self.in_progress:
            self.in_progress.discard(task_id)
        # Cascade failure: find all downstream tasks that depend on the failed task
        # and mark them as BLOCKED, removing from pending to prevent deadlock detection.
        for other_id, other_task in self.tasks_by_id.items():
            if task_id in other_task.dependencies:
                if other_id in self.pending:
                    other_task.status = TaskStatus.BLOCKED
                    other_task.error = f"Blocked by failed dependency: {task_id}"
                    self.pending.discard(other_id)


class TaskScheduler:
    """Schedule tasks based on dynamic dependency graph (Phase 3 optimization).

    Replaces wave-based execution with fine-grained scheduling that starts
    tasks as soon as their dependencies complete. Still respects file
    conflicts which require serialization.
    """

    def __init__(
        self,
        tasks: list[WorkflowTaskState],
        partition_fn,
        execute_task_fn,
        knowledge_rebuild_fn=None,
    ):
        """Initialize scheduler with task list and callbacks.

        Args:
            tasks: List of workflow tasks to execute
            partition_fn: Function to partition tasks by file conflicts
            execute_task_fn: Async callback to execute a single task
            knowledge_rebuild_fn: Optional async callback to rebuild knowledge index
        """
        self.tasks = tasks
        self.readiness = TaskReadinessTracker(tasks)
        self.partition_fn = partition_fn
        self.execute_task_fn = execute_task_fn
        self.knowledge_rebuild_fn = knowledge_rebuild_fn
        self.results: dict[str, Any] = {}
        self._last_rebuild_count = 0

    async def schedule_all(self) -> dict[str, Any]:
        """Execute all tasks dynamically based on dependencies.

        Returns:
            Dictionary mapping task_id to result
        """
        iteration = 0
        rebuild_frequency = 1  # Rebuild after every task completion

        while self.readiness.has_pending():
            iteration += 1
            ready_tasks = self.readiness.get_ready_tasks()

            if not ready_tasks:
                # Deadlock: no tasks ready but some pending
                pending_ids = list(self.readiness.pending | self.readiness.in_progress)
                raise RuntimeError(
                    f"Deadlock: {len(pending_ids)} tasks pending but none ready. "
                    f"Tasks: {pending_ids}. Check for circular dependencies or "
                    f"missing dependency declarations."
                )

            logger.info(
                f"Scheduling iteration {iteration}: {len(ready_tasks)} ready tasks "
                f"({len(self.readiness.completed)} completed, "
                f"{len(self.readiness.in_progress)} in progress)"
            )

            # Partition ready tasks by file conflicts
            no_conflict, conflict = self.partition_fn(ready_tasks)

            # Execute non-conflicting tasks in parallel
            if no_conflict:
                tasks_to_run = []
                for task in no_conflict:
                    self.readiness.mark_started(task.task_id)
                    tasks_to_run.append(self._execute_task(task))

                logger.info(f"  Launching {len(tasks_to_run)} parallel tasks")
                results = await asyncio.gather(*tasks_to_run, return_exceptions=True)

                for task, result in zip(no_conflict, results):
                    if isinstance(result, Exception):
                        logger.error(f"  {task.task_id} failed: {result}")
                        task.status = TaskStatus.FAILED
                        task.error = str(result)
                        # Include failed task in results so callers can inspect outcomes;
                        # downstream tasks are removed from pending by mark_failed (cascade).
                        self.results[task.task_id] = {"error": str(result), "failed": True}
                        self.readiness.mark_failed(task.task_id, {task.task_id})
                    else:
                        self.results[task.task_id] = result
                        self.readiness.mark_completed(task.task_id)

            # Execute conflicting tasks sequentially
            for task in conflict:
                logger.info(f"  Serializing {task.task_id} (file conflict)")
                self.readiness.mark_started(task.task_id)
                try:
                    result = await self.execute_task_fn(task)
                    self.results[task.task_id] = result
                    self.readiness.mark_completed(task.task_id)
                except Exception as e:
                    logger.error(f"  {task.task_id} failed: {e}")
                    task.status = TaskStatus.FAILED
                    task.error = str(e)
                    # Include failed task in results (same contract as parallel path)
                    self.results[task.task_id] = {"error": str(e), "failed": True}
                    self.readiness.mark_failed(task.task_id, {task.task_id})

            # Periodically rebuild knowledge index
            completed_now = len(self.readiness.completed)
            if (
                self.knowledge_rebuild_fn
                and completed_now >= self._last_rebuild_count + rebuild_frequency
            ):
                logger.info(f"  Rebuilding knowledge index after {completed_now} tasks...")
                try:
                    await self.knowledge_rebuild_fn()
                    self._last_rebuild_count = completed_now
                except Exception as e:
                    logger.warning(f"  Knowledge rebuild error (non-fatal): {e}")

        return self.results

    async def _execute_task(self, task: WorkflowTaskState) -> Any:
        """Execute a single task via callback."""
        return await self.execute_task_fn(task)


class WorkflowEngine:
    """Executes a workflow definition step-by-step with full task lifecycle management.

    Supports dependency-aware parallel execution: tasks are scheduled in waves
    based on their dependency graph. Within each wave, independent tasks run
    concurrently (each dispatched to its specialist agent in an isolated worktree).
    Tasks with file conflicts within a wave are serialized.
    """

    def __init__(
        self,
        workflow: WorkflowDefinition,
        state: RunState,
        config: OrchestratorConfig,
        run_logger: RunLogger | None = None,
        project_root: Path | None = None,
        dry_run: bool = False,
        approval_callback: Any | None = None,
        interrupt_manager: Any | None = None,
        confirm_callback: Any | None = None,
        crash_manager: Any | None = None,
        artifact_manager: Any | None = None,
    ) -> None:
        self.workflow = workflow
        self.state = state
        self.config = config
        self.run_logger = run_logger
        self.project_root = project_root or Path.cwd()
        self.dry_run = dry_run
        self.approval_callback = approval_callback
        self.interrupt_manager = interrupt_manager
        self.confirm_callback = confirm_callback
        self.crash_manager = crash_manager
        self.artifact_manager = artifact_manager  # ArtifactManager | None
        self.progress = ProgressTracker(workflow, state)
        self._step_start_times: dict[str, float] = {}
        self._step_start_costs: dict[str, float] = {}  # cumulative cost snapshot at phase start
        self._knowledge_watcher: KnowledgeWatcher | None = None
        # Temporary storage for agent outputs — used to rescue artifacts
        # when agents output JSON in response text instead of calling Write tool.
        self._task_outputs: dict[str, str] = {}  # task_id -> result.output
        self._task_written_files: list[str] = []  # file paths from Write tool calls
        # Phase-scoped artifact cache (initialized per step, cleared at step end)
        self._artifact_cache: ArtifactCache | None = None
        # QA Browser lifecycle: AppTestServer instance held between pre/post hooks
        self._qa_browser_server: Any | None = None

    @property
    def _mcp_servers(self) -> dict[str, Any] | None:
        """Return merged MCP server config for agent invocations.

        Merges knowledge MCP config + test_runner config + research-cache config
        to match engine.py parity.
        """
        servers: dict[str, Any] = {}

        # Knowledge MCP servers
        kc = self.config.knowledge_context
        if kc and kc.mcp_server_config:
            servers.update(kc.mcp_server_config)

        # Test-runner MCP server (fixes pre-existing asymmetry with engine.py)
        try:
            from orchestrator.test_runner import get_test_runner_mcp_config
            if self.config.test_runner.enabled:
                project_root = self.project_root or Path.cwd()
                tr_config = get_test_runner_mcp_config(
                    server_path=self.config.test_runner.server_path,
                    project_root=project_root,
                )
                if tr_config:
                    servers.update(tr_config)
        except Exception:
            pass  # test_runner optional — never crash agent invocation

        # Research-cache MCP server
        rc = self.config.research_cache_context
        if rc and rc.mcp_server_config:
            servers.update(rc.mcp_server_config.get("mcpServers", {}))

        return servers or None

    def _stitch_mcp_config(self) -> dict[str, Any] | None:
        """Build the Stitch MCP server config dict if enabled.

        Reads the API key from config or the STITCH_API_KEY env var.
        Returns a dict suitable for merging into mcp_servers, or None.
        """
        import os

        sc = self.config.stitch_mcp
        if not sc.enabled:
            return None

        api_key = sc.api_key or os.environ.get("STITCH_API_KEY", "")
        if not api_key:
            logger.warning("Stitch MCP enabled but no API key found (config or STITCH_API_KEY env var)")
            return None

        return {
            "stitch": {
                "type": "http",
                "url": sc.url,
                "headers": {"X-Goog-Api-Key": api_key},
            }
        }

    def _mcp_servers_for_role(self, role: str) -> dict[str, Any] | None:
        """Return MCP servers for a specific agent role.

        Merges the base _mcp_servers with role-specific servers (e.g. Stitch
        for frontend roles).
        """
        base = dict(self._mcp_servers or {})

        # Inject Stitch for matching roles
        sc = self.config.stitch_mcp
        if sc.enabled and role in sc.inject_into_roles:
            stitch_cfg = self._stitch_mcp_config()
            if stitch_cfg:
                base.update(stitch_cfg)

        return base or None

    def _checkpoint_state(self) -> None:
        """Persist RunState to disk after each task completes (sub-task-level checkpointing).

        This ensures that if the process is killed mid-step, already-completed
        tasks within that step are recorded and can be skipped on resume.
        """
        from orchestrator.persistence import save_run_state
        save_run_state(self.state, Path(self.state.workspace_dir))

    # ------------------------------------------------------------------
    # Artifact write helpers
    # ------------------------------------------------------------------

    def _record_artifact_metric(self, artifact_type: str, agent: str) -> None:
        """Fire metrics for a successfully saved artifact.

        Calls MonitoringStack.on_artifact_produced() → MetricsManager.record_artifact_produced().
        Failures are swallowed so metrics never block artifact persistence.
        """
        try:
            if self.run_logger and self.run_logger._monitoring:
                self.run_logger._monitoring.on_artifact_produced(artifact_type, agent)
        except Exception as exc:
            logger.debug(f"Metrics recording failed for artifact '{artifact_type}': {exc}")

    def _write_artifact(
        self,
        workspace: Path,
        name: str,
        data: dict,
        agent: str = "orchestrator",
    ) -> None:
        """Write an artifact, routing through ArtifactManager when available.

        Priority:
          1. If self.artifact_manager is set, call save_artifact() — versioned write.
          2. On ArtifactManager error, log a warning and fall back to direct json.dump
             (versioning must never block saves).
          3. If self.artifact_manager is None, write directly via json.dump.

        After a successful save_artifact() call, fires metrics via
        _record_artifact_metric().
        """
        if self.artifact_manager is not None:
            try:
                self.artifact_manager.save_artifact(
                    run_id=self.state.run_id,
                    name=name,
                    data=data,
                    agent=agent,
                )
                self._record_artifact_metric(name, agent)
                return
            except Exception as exc:
                logger.warning(
                    f"ArtifactManager.save_artifact failed for '{name}': {exc} "
                    f"— falling back to direct write"
                )

        # Fallback: direct json.dump (no versioning, no index update)
        artifacts_dir = workspace / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        (artifacts_dir / f"{name}.json").write_text(
            json.dumps(data, indent=2), encoding="utf-8"
        )

    def _emit_phase_complete(
        self,
        step: "WorkflowStepDefinition",
        success: bool,
        artifact_valid: bool | None = None,
    ) -> None:
        """Emit a phase_complete event so MonitoringStack.on_phase_end() is triggered.

        This wires the phase_complete dispatch entry in observability.py, which
        calls MonitoringStack.on_phase_end() → SLOTracker.record_phase_result() and
        SLOTracker.record_artifact_validation().  Without this call those two SLIs
        (phase_duration_p95 and artifact_validation_rate) remain permanently unpopulated.

        Payload keys match what the _phase_complete handler in RunLogger._dispatch_to_monitoring
        expects:
            phase        → phase_name (primary key)
            step         → fallback key
            success      → success flag
            duration_s   → elapsed seconds for this phase
            cost_usd     → cost accumulated during this phase
            artifact_valid → whether all artifacts passed validation (None = unknown)
        """
        if not self.run_logger:
            return

        now = time.time()
        duration_s = now - self._step_start_times.get(step.name, now)

        # Phase cost = cumulative_cost_usd delta since phase start
        start_cost = self._step_start_costs.get(step.name, self.run_logger.cumulative_cost_usd)
        cost_usd = max(0.0, self.run_logger.cumulative_cost_usd - start_cost)

        try:
            self.run_logger.log_event("phase_complete", {
                "phase": step.name,
                "step": step.name,
                "success": success,
                "duration_s": round(duration_s, 3),
                "cost_usd": round(cost_usd, 6),
                "artifact_valid": artifact_valid,
            })
        except Exception as exc:
            # Monitoring must never break the pipeline
            logger.debug(f"Failed to emit phase_complete event for '{step.name}': {exc}")

    async def execute(self) -> RunState:
        """Execute the entire workflow from start to finish."""
        logger.info(f"Starting workflow: {self.workflow.name} ({len(self.workflow.steps)} steps)")

        # Seed the feature_request artifact so steps that depend on it can find it
        self._seed_feature_request_artifact()

        self.progress.show("workflow_start")

        for i, step in enumerate(self.workflow.steps):
            # Skip already-completed steps (for resume)
            if step.name in self.state.completed_steps:
                logger.info(f"Skipping {step.name} (already completed)")
                continue

            self.state.current_step = step.name

            # Interrupt checkpoint: between steps
            if await self._check_interrupt("between_steps"):
                break

            result = await self._execute_step(step)

            if result == "escalate":
                logger.error(f"Step '{step.name}' escalated to human — stopping workflow")
                break
            elif result == "verdict_rejected":
                resolved = await self._handle_verdict_rework(step)
                if not resolved:
                    break
            elif result == "failed":
                routed = await self._handle_step_failure(step)
                if not routed:
                    break

            # Tech stack confirmation: pause after any step that produces
            # the architecture artifact so the user can review tech decisions.
            if (
                result == "completed"
                and "architecture" in step.outputs
                and self.config.tech_stack_confirmation
            ):
                try:
                    from orchestrator.tech_stack import confirm_tech_stack
                    workspace = Path(self.state.workspace_dir)
                    confirm_tech_stack(workspace, dry_run=self.dry_run)
                except KeyboardInterrupt:
                    logger.info("User aborted at tech stack confirmation")
                    self._checkpoint_state()
                    break

            self.progress.show("step_complete")

        self.state.current_step = None
        self.progress.show("workflow_complete")

        # Clean up research-cache MCP config from project
        if (
            self.config.research_cache.enabled
            and self.config.research_cache.cleanup_mcp_config
            and self.config.research_cache_context
        ):
            project_root = self.project_root or Path.cwd()
            cleanup_research_mcp_config(project_root)

        return self.state

    async def rework_unresolved_verdicts(self) -> RunState:
        """Scan completed steps for unresolved negative verdicts and rework them.

        This is used to re-enter the fix→re-review loop for a previous run
        where review/QA artifacts were left with negative verdicts (e.g. the
        pipeline was interrupted, or verdict gating was not yet implemented).
        """
        workspace = Path(self.state.workspace_dir)
        steps_to_rework: list[WorkflowStepDefinition] = []

        for step in self.workflow.steps:
            # Only check steps that have already been completed or have artifacts
            has_verdict_output = any(
                o in self._VERDICT_ARTIFACTS for o in step.outputs
            )
            if not has_verdict_output:
                continue

            verdict_failure = self._check_verdict_gate(step, workspace)
            if verdict_failure:
                steps_to_rework.append(step)
                logger.info(
                    "Found unresolved verdict in step '%s': %s",
                    step.name, verdict_failure,
                )

        if not steps_to_rework:
            print(
                "\n\033[1;32m  No unresolved verdicts found — nothing to rework.\033[0m",
                flush=True,
            )
            return self.state

        print(
            f"\n\033[1;33m  Found {len(steps_to_rework)} step(s) with unresolved verdicts:\033[0m",
            flush=True,
        )
        for step in steps_to_rework:
            print(f"    - {step.name}", flush=True)

        for step in steps_to_rework:
            phase_key = self._step_to_phase_key(step)
            self.state.phases[phase_key] = PhaseState(status=PhaseStatus.RUNNING)
            resolved = await self._handle_verdict_rework(step)
            if not resolved:
                logger.error(
                    "Verdict rework failed for step '%s' — stopping",
                    step.name,
                )
                break

        # --- Final verification: re-scan all reworked steps to confirm verdicts pass ---
        still_failing: list[tuple[str, str]] = []
        for step in steps_to_rework:
            residual = self._check_verdict_gate(step, workspace)
            if residual:
                still_failing.append((step.name, residual))

        if still_failing:
            print(
                f"\n\033[1;31m  VERIFICATION FAILED — {len(still_failing)} step(s) still have negative verdicts:\033[0m",
                flush=True,
            )
            for step_name, error in still_failing:
                print(f"    \033[31m✗\033[0m {step_name}: {error}", flush=True)
        else:
            print(
                f"\n\033[1;32m  VERIFICATION PASSED — all {len(steps_to_rework)} reworked step(s) now have passing verdicts.\033[0m",
                flush=True,
            )

        self.state.current_step = None
        return self.state

    async def _execute_step(self, step: WorkflowStepDefinition) -> str:
        """Execute a single workflow step. Returns 'completed', 'failed', or 'escalate'."""
        step_idx = next((i for i, s in enumerate(self.workflow.steps) if s.name == step.name), 0) + 1
        total_steps = len(self.workflow.steps)
        completed = len(self.state.completed_steps)
        role_title = get_role(step.agent_role).title

        print(
            f"\n\033[1;34m{'━'*60}\033[0m\n"
            f"\033[1;34m  STEP {step_idx}/{total_steps}\033[0m  "
            f"\033[1m{step.name}\033[0m\n"
            f"  \033[2mAgent: {role_title}  │  "
            f"Progress: {completed}/{total_steps} steps complete  │  "
            f"Cost so far: ${self.state.total_cost_usd:.4f}\033[0m\n"
            f"\033[1;34m{'━'*60}\033[0m",
            flush=True,
        )

        phase_key = self._step_to_phase_key(step)
        self.state.phases[phase_key] = PhaseState(status=PhaseStatus.RUNNING)
        self._step_start_times[step.name] = time.time()
        self._step_start_costs[step.name] = (
            self.run_logger.cumulative_cost_usd if self.run_logger else 0.0
        )

        # Initialize artifact cache for this step (phase-scoped lifetime)
        workspace = Path(self.state.workspace_dir)
        self._artifact_cache = ArtifactCache(workspace)
        # Preload all input artifacts required by this step to avoid per-task disk reads
        for artifact_name in step.inputs:
            self._artifact_cache.load_artifact(artifact_name)
        cache_stats = self._artifact_cache.stats()
        logger.info(f"Artifact cache loaded for step '{step.name}': {cache_stats}")

        missing_inputs = self._validate_step_inputs(step)
        if missing_inputs:
            # Auto-generate PRD if it's the only (or one of the) missing artifact(s)
            if "prd" in missing_inputs:
                prd_ok = await self._auto_generate_prd()
                if prd_ok:
                    missing_inputs.remove("prd")

            if missing_inputs:
                self.state.phases[phase_key].status = PhaseStatus.FAILED
                self.state.phases[phase_key].error = f"Missing required inputs: {missing_inputs}"
                return "failed"

        if step.gate == "approval":
            approved = await self._wait_for_approval(step)
            if not approved:
                self.state.phases[phase_key].status = PhaseStatus.SKIPPED
                return "escalate"

        tasks = self._recover_or_create_tasks(step)

        if self.dry_run:
            logger.info(f"[DRY RUN] Would execute step '{step.name}' with {len(tasks)} task(s)")
            waves = _compute_dependency_waves(tasks)
            for wave_num, wave in enumerate(waves, 1):
                wave_ids = [t.task_id for t in wave]
                logger.info(f"  Wave {wave_num}: {wave_ids}")
            for t in tasks:
                role_title = get_role(t.assigned_role).title
                logger.info(f"  - {t.task_id}: {t.description[:60]} [{role_title}]")
                t.status = TaskStatus.COMPLETED
                t.completed_at = datetime.now(timezone.utc)
            # Write stub artifacts so subsequent steps can find their inputs.
            for artifact_name in step.outputs:
                stub_path = workspace / "artifacts" / f"{artifact_name}.json"
                if not stub_path.exists():
                    self._write_artifact(
                        workspace,
                        artifact_name,
                        {"_dry_run_stub": True, "step": step.name},
                        agent="dry_run",
                    )
            self.state.phases[phase_key].status = PhaseStatus.COMPLETED
            self.state.completed_steps.append(step.name)
            self._emit_phase_complete(step, success=True, artifact_valid=True)
            return "completed"

        # === PRE-HOOK: QA Browser lifecycle setup ===
        if step.name == "QA Browser":
            qa_pre_result = await self._qa_browser_pre_hook(step, tasks, workspace)
            if qa_pre_result == "skip":
                # Stub qa_browser_report already written — complete step without agent
                self.state.phases[phase_key].status = PhaseStatus.COMPLETED
                self.state.completed_steps.append(step.name)
                self._emit_phase_complete(step, success=True, artifact_valid=True)
                update_cumulative_context(
                    workspace=workspace,
                    phase_name=step.name,
                    artifacts=list(step.outputs),
                )
                await self._refresh_knowledge(step.name)
                self._task_outputs.clear()
                self._task_written_files.clear()
                return "completed"

        # Fixer retry counter — tracks how many times fixer has retried this step.
        # Initialised here so the while loop below can reference it on each iteration.
        _fixer_retry_count = 0

        while True:
            # Re-initialise artifact cache at the start of each loop iteration.
            # On the very first pass it is already populated (initialised above).
            # On fixer-retry passes the finally block has cleared it, so we reload.
            if self._artifact_cache is None:
                workspace = Path(self.state.workspace_dir)
                self._artifact_cache = ArtifactCache(workspace)
                for artifact_name in step.inputs:
                    self._artifact_cache.load_artifact(artifact_name)

            # Start knowledge watcher for parallel implementation steps
            if (
                step.parallel
                and self.config.knowledge.enabled
                and self.config.knowledge.watcher_enabled
            ):
                await self._start_knowledge_watcher()

            try:
                success = await self._execute_step_tasks(step, tasks)
            finally:
                # Always stop watcher when step completes (success or failure)
                await self._stop_knowledge_watcher()
                # Clear artifact cache when step completes
                if self._artifact_cache:
                    self._artifact_cache.clear()
                    self._artifact_cache = None

            workspace = Path(self.state.workspace_dir)

            # === POST-HOOK: Env Setup — validate docker-compose.yml (AC-008) ===
            if step.name == "Env Setup" and success:
                success = await self._env_setup_post_hook(step, workspace)

            # === POST-HOOK: QA Browser — run Playwright, generate report, teardown ===
            if step.name == "QA Browser" and success:
                await self._qa_browser_post_hook(step, workspace)

            # === FIXER INVOCATION (AC-013 – AC-018): on step failure, try to fix before
            # falling through to on_fail routing. Fixer must never crash the pipeline. ===
            if not success:
                _fixer_should_run = (
                    self.config.fixer.enabled
                    and not step.skip_fixer
                    and _fixer_retry_count < self.config.fixer.max_attempts
                )
                if _fixer_should_run:
                    # Collect error output from all failed tasks for the fixer prompt.
                    _error_output = "\n".join(
                        f"Task {t.task_id}: {t.error}"
                        for t in tasks
                        if t.error
                    ).strip() or "No task-level error details available — check run logs."
                    try:
                        _fixer_fixed = await self._invoke_fixer(step, _error_output, workspace)
                    except Exception:
                        logger.exception("Fixer crashed for step '%s' — treating as escalate", step.name)
                        _fixer_fixed = False
                    if _fixer_fixed:
                        _fixer_retry_count += 1
                        # Reset failed/blocked tasks so the scheduler can re-execute them.
                        for _task in tasks:
                            if _task.status in (TaskStatus.FAILED, TaskStatus.BLOCKED):
                                _task.status = TaskStatus.PENDING
                                _task.error = None
                        logger.info(
                            "Fixer: step '%s' fixed — retrying (fixer attempt %d/%d)",
                            step.name, _fixer_retry_count, self.config.fixer.max_attempts,
                        )
                        continue  # restart while loop → re-execute the step

            # Exit the while loop: proceed to success/failure handling below.
            break

        if success:
            # Artifact rescue & validation retry loop.
            max_art_retries = step.max_retries
            missing_artifacts: list[str] = []
            invalid_artifacts: dict[str, list[str]] = {}  # name -> errors

            for artifact_attempt in range(max_art_retries + 1):
                # --- Check for missing artifacts ---
                missing_artifacts = self._check_missing_artifacts(step, workspace)

                if missing_artifacts:
                    # Layer 1: Search for misplaced files (agent wrote to wrong path / wrong name)
                    self._rescue_misplaced_artifacts(missing_artifacts, workspace)
                    missing_artifacts = self._check_missing_artifacts(step, workspace)

                if missing_artifacts:
                    # Layer 1b: Check files the agent actually wrote via Write tool
                    rescued = self._rescue_from_written_files(missing_artifacts, workspace)
                    if rescued:
                        logger.info(f"Rescued {len(rescued)} artifact(s) from agent-written files: {rescued}")
                    missing_artifacts = self._check_missing_artifacts(step, workspace)

                if missing_artifacts:
                    # Layer 2: Extract artifact JSON from agent output text
                    extracted = self._rescue_artifacts_from_output(missing_artifacts, workspace)
                    if extracted:
                        logger.info(f"Auto-rescued {len(extracted)} artifact(s) from agent output: {extracted}")
                    missing_artifacts = self._check_missing_artifacts(step, workspace)

                if missing_artifacts:
                    # Layer 3: Artifact writer agent
                    missing_files = ", ".join(f"{a}.json" for a in missing_artifacts)
                    logger.warning(
                        f"Artifact(s) not found after step '{step.name}' (attempt {artifact_attempt + 1}) — "
                        f"running artifact-writer retry: {missing_files}"
                    )
                    retry_tasks = self._create_artifact_writer_tasks(
                        step, tasks, missing_artifacts, workspace,
                        escalate=(artifact_attempt > 0),
                    )
                    try:
                        retry_success = await self._execute_step_tasks(step, retry_tasks)
                    finally:
                        await self._stop_knowledge_watcher()
                    if retry_success:
                        missing_artifacts = self._check_missing_artifacts(step, workspace)

                if missing_artifacts:
                    # Artifacts are truly missing — no point validating
                    break

                # --- All files exist — run schema + Pydantic validation ---
                invalid_artifacts = {}
                for artifact_name in step.outputs:
                    artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
                    validation = validate_artifact_file(artifact_path, artifact_name)
                    if not validation.valid:
                        invalid_artifacts[artifact_name] = validation.errors
                        logger.warning(
                            f"Artifact {artifact_name} validation failed "
                            f"(attempt {artifact_attempt + 1}): {validation.errors}"
                        )

                if not invalid_artifacts:
                    break  # All artifacts present and valid

                # Structural errors (missing top-level required fields): the partial
                # artifact contains most of the document — save it and spawn one focused
                # agent per missing field in parallel, then merge the patches.
                if _has_structural_errors(invalid_artifacts):
                    logger.warning(
                        f"Structural schema errors detected in {list(invalid_artifacts)} "
                        f"(missing top-level required fields) — attempting parallel field repair"
                    )
                    repaired = await self._attempt_parallel_field_repair(
                        step, invalid_artifacts, workspace
                    )
                    if repaired:
                        # Re-validate after merge
                        invalid_artifacts = {}
                        for artifact_name in step.outputs:
                            artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
                            validation = validate_artifact_file(artifact_path, artifact_name)
                            if not validation.valid:
                                invalid_artifacts[artifact_name] = validation.errors
                        if not invalid_artifacts:
                            break  # Parallel field repair succeeded
                        logger.warning(
                            "Parallel field repair merged but artifact still invalid "
                            f"{list(invalid_artifacts)} — falling back to full re-execution"
                        )
                    else:
                        logger.warning(
                            "Parallel field repair produced no patches — "
                            "falling back to full re-execution"
                        )
                    break  # Fall through to full step re-execution

                # Validation failed — try repair if we have retries left
                if artifact_attempt < max_art_retries:
                    logger.info(
                        f"Running validation repair for {list(invalid_artifacts)} "
                        f"(attempt {artifact_attempt + 1}/{max_art_retries})"
                    )
                    repair_tasks = self._create_validation_repair_tasks(
                        step, invalid_artifacts, workspace,
                        escalate=(artifact_attempt > 0),
                    )
                    try:
                        await self._execute_step_tasks(step, repair_tasks)
                    finally:
                        await self._stop_knowledge_watcher()
                # Loop back to re-check

            # --- Post-loop: full step retry as final fallback ---
            if (missing_artifacts or invalid_artifacts) and not self.state.phases[phase_key].artifact_retry_exhausted:
                # Budget check before expensive full-step retry
                budget_ok = True
                if self.run_logger and self.config.max_budget_usd:
                    budget_ok = self.run_logger.check_budget(self.config.max_budget_usd) != "exceeded"

                if budget_ok:
                    self.state.phases[phase_key].artifact_retry_exhausted = True
                    error_context = self._build_artifact_error_context(missing_artifacts, invalid_artifacts)
                    logger.warning(
                        f"Artifact rescue exhausted for '{step.name}' — "
                        f"performing full step re-execution with error context"
                    )
                    _error_marker = "--- ARTIFACT ERROR CONTEXT"
                    for task in tasks:
                        if (
                            task.status == TaskStatus.COMPLETED
                            and not invalid_artifacts
                            and not missing_artifacts
                        ):
                            continue  # preserve tasks only when ALL outputs are present and valid
                        task.status = TaskStatus.PENDING
                        # Replace any existing error context rather than accumulating duplicates
                        if _error_marker in task.description:
                            idx = task.description.index(_error_marker)
                            task.description = task.description[:idx].rstrip() + f"\n\n{error_context}"
                        else:
                            task.description += f"\n\n{error_context}"
                        task.retry_count = 0
                    try:
                        success = await self._execute_step_tasks(step, tasks)
                    finally:
                        await self._stop_knowledge_watcher()
                    if success:
                        # Re-validate after full retry
                        missing_artifacts = self._check_missing_artifacts(step, workspace)
                        invalid_artifacts = {}
                        if not missing_artifacts:
                            for artifact_name in step.outputs:
                                artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
                                validation = validate_artifact_file(artifact_path, artifact_name)
                                if not validation.valid:
                                    invalid_artifacts[artifact_name] = validation.errors

            # --- Final verdict ---
            if missing_artifacts:
                missing_files = ", ".join(f"{a}.json" for a in missing_artifacts)
                self.state.phases[phase_key].status = PhaseStatus.FAILED
                self.state.phases[phase_key].error = f"Artifact(s) not written to disk: {missing_files}"
                self._emit_phase_complete(step, success=False, artifact_valid=False)
                return "failed"

            if invalid_artifacts:
                self.state.phases[phase_key].status = PhaseStatus.FAILED
                self.state.phases[phase_key].error = f"Artifact validation: {invalid_artifacts}"
                self._emit_phase_complete(step, success=False, artifact_valid=False)
                return "failed"

            # If an implementation step wrote a review.json that isn't in its
            # declared outputs, rename it so it doesn't collide with the
            # downstream Code Review step's artifact.
            if "review" not in step.outputs and step.parallel:
                stale_review = workspace / "artifacts" / "review.json"
                if stale_review.exists():
                    dest = workspace / "artifacts" / f"review-impl-{step.name.lower().replace(' ', '_')}.json"
                    stale_review.rename(dest)
                    logger.info(
                        "Renamed stale review.json written by implementation step '%s' → %s",
                        step.name, dest.name,
                    )

            # --- Verdict gate: check review/QA/security verdicts before advancing ---
            verdict_failure = self._check_verdict_gate(step, workspace)
            if verdict_failure:
                logger.warning(
                    "Step '%s' produced valid artifacts but verdict is negative: %s",
                    step.name, verdict_failure,
                )
                self.state.phases[phase_key].error = verdict_failure
                return "verdict_rejected"

            self.state.phases[phase_key].status = PhaseStatus.COMPLETED
            self.state.completed_steps.append(step.name)
            self._emit_phase_complete(step, success=True, artifact_valid=True)
            update_cumulative_context(
                workspace=workspace,
                phase_name=step.name,
                artifacts=list(step.outputs),
            )
            await self._refresh_knowledge(step.name)
            self._task_outputs.clear()
            self._task_written_files.clear()
            return "completed"
        else:
            # === CLEANUP: Stop QA Browser server on agent failure ===
            if step.name == "QA Browser" and self._qa_browser_server is not None:
                try:
                    await self._qa_browser_server.stop()
                except Exception as _qa_exc:
                    logger.warning("QA Browser: server stop error on failure (non-fatal): %s", _qa_exc)
                self._qa_browser_server = None

            self.state.phases[phase_key].status = PhaseStatus.FAILED
            self._emit_phase_complete(step, success=False, artifact_valid=None)
            self._task_outputs.clear()
            self._task_written_files.clear()
            return "failed"

    # ------------------------------------------------------------------
    # Fixer invocation (inline post-failure hook)
    # ------------------------------------------------------------------

    async def _invoke_fixer(
        self,
        step: "WorkflowStepDefinition",
        error_output: str,
        workspace: Path,
    ) -> bool:
        """Invoke the Fixer agent after a step failure.

        Returns True when the fixer's verdict is 'fixed' (the caller should
        retry the failed step), or False when the verdict is 'escalate' (fall
        through to on_fail routing).

        ALL exceptions are caught and swallowed so that a broken fixer can
        never crash the pipeline — the caller will simply fall through to
        on_fail as if the fixer had not been enabled.

        Gates checked (before invoking the agent):
          1. fixer.enabled must be True (config guard; also checked by caller).
          2. speed_mode must be in fixer.speed_modes (e.g. turbo is excluded).
        """
        try:
            fixer_cfg = self.config.fixer

            # Gate 1: fixer must be enabled (defensive check; caller also checks).
            if not fixer_cfg.enabled:
                return False

            # Gate 2: speed_mode must be in the allowed list.
            speed_mode = self.config.speed_mode
            if speed_mode is not None:
                speed_val = (
                    speed_mode.value if hasattr(speed_mode, "value") else str(speed_mode)
                )
                if speed_val not in fixer_cfg.speed_modes:
                    logger.info(
                        "Fixer: speed_mode=%s not in fixer.speed_modes=%s — skipping fixer "
                        "for step '%s'",
                        speed_val, fixer_cfg.speed_modes, step.name,
                    )
                    return False

            logger.info(
                "Fixer: invoking fixer agent for failed step '%s'", step.name
            )

            # Build fixer prompt using the existing phases helper.
            from orchestrator.phases import build_fixer_prompt
            prompt = build_fixer_prompt(
                feature_request=self.state.feature_request,
                workspace=workspace,
                config=self.config,
                task_data={
                    "failed_step": step.name,
                    "error_output": error_output,
                },
            )

            # Invoke the fixer agent (Sonnet, 25 max turns — per architecture).
            invocation = AgentInvocation(
                agent_name="fixer",
                prompt=prompt,
                model=ModelTier.SONNET,
                max_turns=25,
                workspace_dir=str(workspace),
                project_root=str(self.project_root),
                mcp_servers=self._mcp_servers,
            )
            result = await invoke_agent(invocation, run_state=self.state)

            # Accumulate cost and log the invocation.
            self.state.total_cost_usd += result.cost_usd
            if self.run_logger:
                self.run_logger.log_event("fixer_invoke", {
                    "step": step.name,
                    "agent_success": result.success,
                    "cost_usd": result.cost_usd,
                    "turns_used": result.turns_used,
                })

            # Read fixer_report.json to determine verdict.
            fixer_report_path = workspace / "artifacts" / "fixer_report.json"
            if not fixer_report_path.exists():
                logger.warning(
                    "Fixer: fixer_report.json not found after invocation for step '%s' "
                    "— treating as escalate",
                    step.name,
                )
                return False

            try:
                report = json.loads(fixer_report_path.read_text())
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(
                    "Fixer: could not parse fixer_report.json for step '%s': %s "
                    "— treating as escalate",
                    step.name, exc,
                )
                return False

            verdict = report.get("verdict", "escalate")
            logger.info(
                "Fixer: verdict='%s' for step '%s' (confidence=%s)",
                verdict, step.name, report.get("confidence"),
            )
            return verdict == "fixed"

        except Exception as exc:
            # Fixer must NEVER crash the pipeline — swallow all exceptions.
            logger.warning(
                "Fixer: unexpected error for step '%s' (swallowed, falling through to "
                "on_fail): %s",
                step.name, exc,
            )
            return False

    # ------------------------------------------------------------------
    # Env Setup post-hook
    # ------------------------------------------------------------------

    async def _env_setup_post_hook(
        self,
        step: "WorkflowStepDefinition",
        workspace: Path,
    ) -> bool:
        """Post-hook for the Env Setup step: validate that docker-compose.yml was written.

        Returns True when validation passes (step may continue to artifact
        validation).  Returns False to fail the Env Setup step immediately
        with a descriptive error (AC-008).
        """
        phase_key = self._step_to_phase_key(step)

        # Agents write docker-compose.yml to the project root (generated project dir).
        # Fall back to checking workspace root too in case the agent used that path.
        compose_candidates = [
            self.project_root / "docker-compose.yml",
            workspace / "docker-compose.yml",
        ]
        compose_found = next((p for p in compose_candidates if p.exists()), None)

        if compose_found is None:
            checked = ", ".join(str(p) for p in compose_candidates)
            msg = (
                f"Env Setup post-hook: docker-compose.yml not found "
                f"(checked: {checked}). "
                "The env_setup_engineer must write this file — failing Env Setup step (AC-008)."
            )
            logger.error("%s", msg)
            if phase_key in self.state.phases:
                self.state.phases[phase_key].error = msg
            return False

        logger.info("Env Setup post-hook: docker-compose.yml validated at %s", compose_found)
        return True

    # ------------------------------------------------------------------
    # QA Browser pre/post hooks and helpers
    # ------------------------------------------------------------------

    async def _qa_browser_pre_hook(
        self,
        step: "WorkflowStepDefinition",
        tasks: list["WorkflowTaskState"],
        workspace: Path,
    ) -> str | None:
        """Pre-hook for the QA Browser step.

        Performs:
        1. Stack detection
        2. Speed-mode gate (turbo/standard → stub report)
        3. has_frontend gate (False → stub report)
        4. Docker Compose up via AppTestServer.start_dependencies()
        5. Package installation via AppTestServer.install_packages()
        6. Seed-script execution via AppTestServer.run_seed_script()
        7. base_url injection into task descriptions

        Returns:
            ``"skip"`` — stub qa_browser_report written; skip agent execution.
            ``None``   — proceed with agent execution (server is running, base_url injected).
        """
        # === (1) Stack detection ===
        try:
            from orchestrator.stack_detector import detect_stack
            stack_info = detect_stack(self.project_root)
            logger.info(
                "QA Browser pre-hook: stack=%s has_frontend=%s",
                stack_info.framework, stack_info.has_frontend,
            )
        except Exception as exc:
            logger.warning("QA Browser pre-hook: stack detection error: %s — treating as unknown", exc)
            stack_info = None

        # === (2) Speed-mode gate ===
        speed_mode = self.config.speed_mode
        if speed_mode is not None:
            speed_val = speed_mode.value if hasattr(speed_mode, "value") else str(speed_mode)
            if speed_val in ("turbo", "standard"):
                logger.info(
                    "QA Browser pre-hook: speed_mode=%s — skipping browser QA (AC-006/AC-007)",
                    speed_val,
                )
                self._write_stub_qa_browser_report(
                    workspace,
                    reason=f"speed_mode={speed_val}",
                    stack_info=stack_info,
                )
                return "skip"

        # === (3) has_frontend gate ===
        if stack_info is not None and not stack_info.has_frontend:
            logger.info(
                "QA Browser pre-hook: has_frontend=False (stack=%s) — skipping browser QA",
                stack_info.framework,
            )
            self._write_stub_qa_browser_report(
                workspace,
                reason=f"no_frontend (stack={stack_info.framework})",
                stack_info=stack_info,
            )
            return "skip"

        # === (4)/(5)/(6) Start server, install packages, run seed script ===
        try:
            from orchestrator.app_server import AppTestServer
            server = AppTestServer(project_root=self.project_root, stack=stack_info)
            self._qa_browser_server = server
            base_url = await server.start()
            logger.info("QA Browser pre-hook: dev server healthy at %s", base_url)
            # Run optional seed script after server is healthy
            await server.run_seed_script()
        except Exception as exc:
            stderr_snippet = str(exc)[:2000]
            logger.error("QA Browser pre-hook: server startup failed: %s", stderr_snippet)
            # AC-010: failed server startup → server_status='failed' with stderr in report
            self._write_artifact(
                workspace,
                "qa_browser_report",
                {
                    "server_status": "failed",
                    "server_error": stderr_snippet,
                    "stack_detected": stack_info.framework if stack_info else None,
                    "base_url": None,
                    "test_results": [],
                    "tests_passed": 0,
                    "tests_failed": 0,
                    "tests_skipped": 0,
                    "console_errors": [],
                    "issues": [f"Server startup failed: {stderr_snippet[:500]}"],
                    "verdict": "fail",
                },
                agent="orchestrator",
            )
            self._qa_browser_server = None
            return "skip"

        # === (7) Inject base_url into agent task descriptions ===
        base_url = self._qa_browser_server.base_url
        dev_server_context = (
            f"## Dev Server Context\n\n"
            f"The application dev server is already running and healthy.\n"
            f"Use this base URL for all browser tests:\n\n"
            f"    BASE_URL={base_url}\n\n"
            f"Generate Playwright TypeScript test files in the `tests/e2e/` directory "
            f"of the generated project. Each test file should correspond to one or more "
            f"acceptance criteria from the PRD and must reference the AC IDs in test "
            f"titles (e.g. `test('AC-001 – user can login', ...)`).\n\n"
        )
        for task in tasks:
            task.description = dev_server_context + task.description

        return None  # proceed with agent execution

    async def _qa_browser_post_hook(
        self,
        step: "WorkflowStepDefinition",
        workspace: Path,
    ) -> None:
        """Post-hook for the QA Browser step.

        Performs:
        8.  Run generated Playwright tests (``npx playwright test --reporter=json``, 120 s)
        9.  Parse JSON results and map to acceptance criteria
        10. Write qa_browser_report.json
        11. Stop AppTestServer + docker compose down
        """
        import subprocess as _subprocess

        server = self._qa_browser_server
        base_url = server.base_url if server else None
        stack_name = server.stack.framework if (server and server.stack) else None

        # === (8) Run Playwright tests ===
        playwright_results: dict | None = None
        playwright_stderr = ""
        try:
            logger.info(
                "QA Browser post-hook: running 'npx playwright test --reporter=json' (timeout=120s)"
            )
            proc_result = await asyncio.get_event_loop().run_in_executor(
                None,
                lambda: _subprocess.run(
                    ["npx", "playwright", "test", "--reporter=json"],
                    cwd=self.project_root,
                    capture_output=True,
                    timeout=120,
                ),
            )
            stdout = proc_result.stdout.decode(errors="replace")
            playwright_stderr = proc_result.stderr.decode(errors="replace")
            # === (9) Parse JSON results ===
            try:
                playwright_results = json.loads(stdout)
            except json.JSONDecodeError:
                logger.warning(
                    "QA Browser post-hook: Playwright output is not valid JSON "
                    "(exit=%d, stdout[:300]=%s)",
                    proc_result.returncode, stdout[:300],
                )
        except _subprocess.TimeoutExpired:
            logger.error("QA Browser post-hook: Playwright tests timed out after 120 s (AC-012)")
        except FileNotFoundError:
            logger.warning(
                "QA Browser post-hook: 'npx' not found — Playwright unavailable (AC-011/AC-012)"
            )
        except Exception as exc:
            logger.error("QA Browser post-hook: Playwright execution error: %s", exc)

        # === (10) Construct qa_browser_report.json ===
        try:
            qa_report = self._build_qa_browser_report(
                workspace=workspace,
                playwright_results=playwright_results,
                base_url=base_url,
                stack_name=stack_name,
                playwright_stderr=playwright_stderr,
            )
        except Exception as exc:
            logger.error("QA Browser post-hook: report construction failed: %s", exc)
            qa_report = {
                "server_status": "started" if base_url else "skipped",
                "server_error": None,
                "stack_detected": stack_name,
                "base_url": base_url,
                "test_results": [],
                "tests_passed": 0,
                "tests_failed": 0,
                "tests_skipped": 0,
                "console_errors": [],
                "issues": [f"Report construction error: {exc}"],
                "verdict": "fail",
            }

        self._write_artifact(workspace, "qa_browser_report", qa_report, agent="orchestrator")
        logger.info(
            "QA Browser post-hook: qa_browser_report written (verdict=%s, passed=%d, failed=%d, skipped=%d)",
            qa_report.get("verdict"),
            qa_report.get("tests_passed", 0),
            qa_report.get("tests_failed", 0),
            qa_report.get("tests_skipped", 0),
        )

        # === (11) Cleanup — stop AppTestServer + docker compose down ===
        if server is not None:
            try:
                await server.stop()
                logger.info("QA Browser post-hook: dev server stopped")
            except Exception as exc:
                logger.warning("QA Browser post-hook: server stop error (non-fatal): %s", exc)
            self._qa_browser_server = None

    def _write_stub_qa_browser_report(
        self,
        workspace: Path,
        reason: str,
        stack_info: Any = None,
    ) -> None:
        """Write a stub qa_browser_report.json for skipped QA Browser phases.

        Used when the speed-mode gate or has_frontend gate fires, or when the
        server fails to start.
        """
        self._write_artifact(
            workspace,
            "qa_browser_report",
            {
                "server_status": "skipped",
                "server_error": None,
                "stack_detected": stack_info.framework if stack_info else None,
                "base_url": None,
                "test_results": [],
                "tests_passed": 0,
                "tests_failed": 0,
                "tests_skipped": 0,
                "console_errors": [],
                "issues": [f"QA Browser phase skipped: {reason}"],
                "verdict": "warn",
            },
            agent="orchestrator",
        )
        logger.info("QA Browser: stub report written (reason=%s)", reason)

    def _build_qa_browser_report(
        self,
        workspace: Path,
        playwright_results: dict | None,
        base_url: str | None,
        stack_name: str | None,
        playwright_stderr: str = "",
    ) -> dict:
        """Build the qa_browser_report dict from Playwright JSON test output.

        Maps Playwright test results to acceptance-criteria IDs extracted from
        ``prd.json``.  When Playwright output is unavailable the report marks
        all ACs as skipped.
        """
        # Load acceptance criteria from prd.json (best-effort)
        prd_path = workspace / "artifacts" / "prd.json"
        acceptance_criteria: list = []
        try:
            if prd_path.exists():
                prd_data = json.loads(prd_path.read_text())
                acceptance_criteria = prd_data.get("acceptance_criteria", [])
        except Exception as exc:
            logger.debug("QA Browser: could not load prd.json for AC mapping: %s", exc)

        tests_passed = 0
        tests_failed = 0
        tests_skipped = 0
        test_results: list[dict] = []
        console_errors: list[str] = []
        issues: list[str] = []

        if playwright_results is not None:
            # Playwright JSON reporter top-level schema:
            # { stats: {expected, unexpected, skipped, ...}, suites: [...] }
            stats = playwright_results.get("stats", {})
            tests_passed = stats.get("expected", 0)
            tests_failed = stats.get("unexpected", 0)
            tests_skipped = stats.get("skipped", 0)

            # Recursively collect all test leaves from the suite tree
            all_tests: list[dict] = []
            for suite in playwright_results.get("suites", []):
                all_tests.extend(self._extract_playwright_tests(suite))

            # Map collected tests to ACs
            test_results = self._map_tests_to_acs(all_tests, acceptance_criteria)

            # Extract console error attachments
            console_errors = self._extract_playwright_console_errors(playwright_results)
        else:
            # Playwright unavailable — mark all ACs as skipped
            for ac in acceptance_criteria:
                if isinstance(ac, dict):
                    ac_id = ac.get("id", "AC-???")
                    criteria_text = ac.get("description", ac.get("criteria", str(ac)))
                else:
                    ac_id = str(ac)
                    criteria_text = str(ac)
                test_results.append({
                    "ac_id": ac_id,
                    "criteria": criteria_text,
                    "status": "skipped",
                    "test_file": None,
                    "duration_ms": None,
                    "error_message": "Playwright not available or test execution failed",
                    "screenshot_path": None,
                })
            tests_skipped = len(test_results)
            issues.append("Playwright test runner not available or failed to execute")
            if playwright_stderr:
                issues.append(f"Playwright stderr: {playwright_stderr[:500]}")

        # Determine overall verdict
        if tests_failed > 0:
            verdict = "fail"
        elif tests_skipped > 0 and tests_passed == 0:
            verdict = "warn"
        else:
            verdict = "pass"

        return {
            "server_status": "started" if base_url else "skipped",
            "server_error": None,
            "stack_detected": stack_name,
            "base_url": base_url,
            "test_results": test_results,
            "tests_passed": tests_passed,
            "tests_failed": tests_failed,
            "tests_skipped": tests_skipped,
            "console_errors": console_errors,
            "issues": issues,
            "verdict": verdict,
        }

    def _extract_playwright_tests(self, suite: dict) -> list[dict]:
        """Recursively extract all test leaves from a Playwright JSON suite node."""
        tests: list[dict] = []
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                results_data = test.get("results", [])
                duration_ms = sum(r.get("duration", 0) for r in results_data)
                error_msgs = [
                    r.get("error", {}).get("message", "")
                    for r in results_data
                    if r.get("error")
                ]
                tests.append({
                    "title": spec.get("title", ""),
                    "suite_title": suite.get("title", ""),
                    "file": suite.get("file", spec.get("file", "")),
                    "status": test.get("status", "skipped"),
                    "duration_ms": duration_ms,
                    "errors": [e for e in error_msgs if e],
                })
        for sub_suite in suite.get("suites", []):
            tests.extend(self._extract_playwright_tests(sub_suite))
        return tests

    def _map_tests_to_acs(
        self,
        tests: list[dict],
        acceptance_criteria: list,
    ) -> list[dict]:
        """Map Playwright test results to acceptance-criteria IDs.

        Searches test title and suite title for AC-NNN references.  Tests
        without an AC reference are recorded under ``"AC-UNKNOWN"``.  ACs not
        covered by any test are appended as ``"skipped"`` entries.
        """
        import re as _re

        ac_pattern = _re.compile(r"AC-\d+", _re.IGNORECASE)

        # Build AC lookup: upper-case id → description text
        ac_map: dict[str, str] = {}
        for ac in acceptance_criteria:
            if isinstance(ac, dict):
                ac_id = ac.get("id", "")
                ac_desc = ac.get("description", ac.get("criteria", str(ac)))
            else:
                ac_id = str(ac)
                ac_desc = str(ac)
            if ac_id:
                ac_map[ac_id.upper()] = ac_desc

        results: list[dict] = []
        for test in tests:
            combined_title = test.get("title", "") + " " + test.get("suite_title", "")
            ac_matches = ac_pattern.findall(combined_title)

            # Normalise Playwright status → BrowserTestResult status
            pw_status = test.get("status", "skipped")
            if pw_status in ("passed", "expected"):
                status = "passed"
            elif pw_status in ("failed", "unexpected", "flaky"):
                status = "failed"
            else:
                status = "skipped"

            error_msgs = test.get("errors", [])
            error_msg = "; ".join(error_msgs[:3]) if error_msgs else None
            test_file = test.get("file") or None
            duration_ms = test.get("duration_ms")

            if ac_matches:
                for ac_id in ac_matches:
                    ac_key = ac_id.upper()
                    results.append({
                        "ac_id": ac_id,
                        "criteria": ac_map.get(ac_key, ac_id),
                        "status": status,
                        "test_file": test_file,
                        "duration_ms": duration_ms,
                        "error_message": error_msg,
                        "screenshot_path": None,
                    })
            else:
                results.append({
                    "ac_id": "AC-UNKNOWN",
                    "criteria": test.get("title", "Unknown test"),
                    "status": status,
                    "test_file": test_file,
                    "duration_ms": duration_ms,
                    "error_message": error_msg,
                    "screenshot_path": None,
                })

        # Add skipped entries for ACs with no test coverage
        tested_ac_ids = {r["ac_id"].upper() for r in results}
        for ac_id, ac_desc in ac_map.items():
            if ac_id not in tested_ac_ids:
                results.append({
                    "ac_id": ac_id,
                    "criteria": ac_desc,
                    "status": "skipped",
                    "test_file": None,
                    "duration_ms": None,
                    "error_message": "No Playwright test generated for this AC",
                    "screenshot_path": None,
                })

        return results

    def _extract_playwright_console_errors(self, playwright_results: dict) -> list[str]:
        """Extract console error entries from Playwright JSON report attachments."""
        errors: list[str] = []
        for suite in playwright_results.get("suites", []):
            for spec in suite.get("specs", []):
                for test in spec.get("tests", []):
                    for result in test.get("results", []):
                        for attachment in result.get("attachments", []):
                            if attachment.get("name") in ("console_errors", "console-errors"):
                                body = attachment.get("body", "")
                                if body:
                                    errors.append(body)
        return errors[:20]  # cap to avoid oversized reports

    # ------------------------------------------------------------------
    # (end of QA Browser / Env Setup hooks)
    # ------------------------------------------------------------------

    def _check_missing_artifacts(
        self, step: WorkflowStepDefinition, workspace: Path,
    ) -> list[str]:
        """Return names of output artifacts that don't exist on disk."""
        missing: list[str] = []
        for artifact_name in step.outputs:
            artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
            if not artifact_path.exists():
                missing.append(artifact_name)
        return missing

    # ------------------------------------------------------------------
    # Artifact rescue — delegates to module-level standalone functions
    # ------------------------------------------------------------------

    def _rescue_misplaced_artifacts(
        self, missing: list[str], workspace: Path,
    ) -> list[str]:
        """Search for artifacts written to wrong paths and move them."""
        return _rescue_misplaced_artifacts(missing, workspace, self.project_root)

    def _rescue_from_written_files(
        self, missing: list[str], workspace: Path,
    ) -> list[str]:
        """Rescue artifacts by checking files the agent actually wrote via Write tool.

        The agent may have written the artifact to a wrong filename (e.g.,
        benchmark-report.json instead of benchmark_report.json). This method
        checks recorded Write tool paths against missing artifacts using
        fuzzy filename matching.
        """
        if not self._task_written_files:
            return []

        artifacts_dir = workspace / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        rescued: list[str] = []

        for artifact_name in list(missing):
            canonical = artifacts_dir / f"{artifact_name}.json"
            if canonical.exists():
                continue

            expected_stem = _normalize_artifact_stem(artifact_name)

            for written_path_str in self._task_written_files:
                written_path = Path(written_path_str)
                if not written_path.exists() or not written_path.is_file():
                    continue
                if written_path == canonical:
                    continue

                # Check if this written file matches the expected artifact
                if _normalize_artifact_stem(written_path.stem) == expected_stem:
                    try:
                        written_path.rename(canonical)
                        logger.info(
                            f"Rescued artifact '{artifact_name}' from agent-written file: "
                            f"'{written_path.name}' → {canonical}"
                        )
                        rescued.append(artifact_name)
                        break
                    except OSError:
                        pass

        return rescued

    def _rescue_artifacts_from_output(
        self, missing: list[str], workspace: Path,
    ) -> list[str]:
        """Extract artifact JSON from stored agent output text.

        When artifact_manager is available, routes each rescued artifact through
        _write_artifact() so versioning and indexing are captured.  Falls back to
        the module-level helper (direct json.dump) when artifact_manager is None.
        """
        if not self._task_outputs:
            return []
        combined_output = "\n\n".join(self._task_outputs.values())

        if self.artifact_manager is None:
            # No versioning — delegate entirely to the module-level rescue helper.
            return _rescue_artifacts_from_output(combined_output, missing, workspace)

        # With artifact_manager: parse JSON blocks and route each write through
        # _write_artifact() (which handles save_artifact + fallback + metrics).
        json_blocks = _parse_json_blocks(combined_output)
        if not json_blocks:
            return []

        from orchestrator.validation import _fix_invalid_json_escapes

        rescued: list[str] = []
        remaining = list(missing)
        artifacts_dir = workspace / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        for block in sorted(json_blocks, key=len, reverse=True):
            if not remaining:
                break
            try:
                data = json.loads(block)
            except json.JSONDecodeError:
                try:
                    data = json.loads(_fix_invalid_json_escapes(block))
                except json.JSONDecodeError:
                    continue
            if not isinstance(data, dict):
                continue
            match = _match_json_to_artifact(data, remaining)
            if match:
                try:
                    self._write_artifact(workspace, match, data, agent="rescue")
                    logger.info(
                        f"Rescued artifact '{match}' from agent output ({len(block)} bytes)"
                    )
                    rescued.append(match)
                    remaining.remove(match)
                except OSError as exc:
                    logger.warning(f"Failed to write rescued artifact '{match}': {exc}")

        return rescued

    def _create_artifact_writer_tasks(
        self,
        step: WorkflowStepDefinition,
        original_tasks: list[WorkflowTaskState],
        missing_artifacts: list[str],
        workspace: Path,
        escalate: bool = False,
    ) -> list[WorkflowTaskState]:
        """Create lightweight retry tasks focused solely on writing artifacts.

        Instead of re-running the full agent, this creates a targeted prompt
        that includes any prior output and asks the agent to just write the file.
        Uses fewer max_turns since the only job is to call Write.

        Phase 2 optimization: Batches missing artifacts in groups of up to 3
        to reduce the number of serial writer task attempts.
        """
        artifacts_dir = workspace / "artifacts"

        # Gather any prior output to feed into the retry
        prior_output = "\n\n".join(self._task_outputs.values()).strip()
        prior_section = ""
        if prior_output:
            # Cap at 16KB to avoid prompt bloat
            if len(prior_output) > 16000:
                prior_output = prior_output[:15997] + "..."
            prior_section = (
                f"\n\n## Previous Agent Output (extract the artifact from this)\n\n"
                f"{prior_output}\n"
            )

        # Phase 2: Batch artifacts in groups of up to 3 to reduce task count
        batch_size = 3
        batches = [
            missing_artifacts[i : i + batch_size]
            for i in range(0, len(missing_artifacts), batch_size)
        ]

        retry_tasks: list[WorkflowTaskState] = []
        for batch_idx, artifact_batch in enumerate(batches, 1):
            batch_ids = ", ".join(artifact_batch)

            # Build context for each artifact in this batch
            batch_context = []
            all_schemas = []

            from orchestrator.models import ARTIFACT_MODELS

            for artifact_name in artifact_batch:
                artifact_path = artifacts_dir / f"{artifact_name}.json"
                batch_context.append(f"- {artifact_path}")

                # Get schema for this artifact
                model_cls = ARTIFACT_MODELS.get(artifact_name)
                if model_cls:
                    try:
                        schema_json = json.dumps(model_cls.model_json_schema(), indent=2)
                        if len(schema_json) <= 2000:
                            all_schemas.append(
                                f"### {artifact_name}.json Schema\n```json\n{schema_json}\n```"
                            )
                    except Exception:
                        pass

            batch_context_str = "\n".join(batch_context)
            schemas_str = "\n\n".join(all_schemas)

            # Read any input artifacts for context
            input_context = ""
            for inp in step.inputs:
                inp_path = artifacts_dir / f"{inp}.json"
                if inp_path.exists():
                    try:
                        content = inp_path.read_text()
                        if len(content) > 3000:
                            content = content[:2997] + "..."
                        input_context += f"\n### {inp}.json\n```json\n{content}\n```\n"
                    except OSError:
                        pass

            schema_section = ""
            if schemas_str:
                schema_section = f"\n## Required JSON Schemas\n\n{schemas_str}\n\n"

            description = (
                f"BATCH ARTIFACT WRITER TASK — create {len(artifact_batch)} files (batch {batch_idx}):\n\n"
                f"{batch_context_str}\n\n"
                f"## Instructions\n\n"
                f"1. Use the Write tool to create EACH file at its exact path\n"
                f"2. Each file MUST contain valid JSON\n"
                f"3. Use snake_case for all JSON keys (e.g. 'test_results', NOT 'testResults')\n"
                f"4. Do NOT output JSON in your response — ONLY use the Write tool\n"
                f"5. After writing each file, use Read to verify it exists\n"
                f"6. Create ALL {len(artifact_batch)} artifact(s) in this batch\n"
                f"{schema_section}"
                f"Feature request: {self.state.feature_request}\n"
                f"{input_context}{prior_section}"
            )

            # Use the original task's role or step's agent role
            role = original_tasks[0].assigned_role if original_tasks else step.agent_role
            retry_tasks.append(WorkflowTaskState(
                task_id=f"ARTIFACT-WRITE-BATCH-{batch_idx}",
                workflow_step=step.name,
                description=description,
                assigned_role=role,
                dependencies=[],
                expected_outputs=artifact_batch,
                override_max_turns=min(15, 5 + len(artifact_batch) * 2),  # More turns for batch
            ))
        return retry_tasks

    # ------------------------------------------------------------------
    # Parallel field-repair: generate missing top-level fields in parallel
    # then merge with the saved partial artifact.
    # ------------------------------------------------------------------

    def _save_partial_artifact(self, artifact_name: str, workspace: Path) -> Path | None:
        """Copy the current (invalid) artifact to {name}.partial.json for repair context."""
        src = workspace / "artifacts" / f"{artifact_name}.json"
        dst = workspace / "artifacts" / f"{artifact_name}.partial.json"
        if src.exists():
            dst.write_text(src.read_text())
            return dst
        return None

    def _create_field_repair_tasks(
        self,
        step: WorkflowStepDefinition,
        artifact_name: str,
        partial_path: Path,
        missing_fields: list[str],
        workspace: Path,
    ) -> list[WorkflowTaskState]:
        """Create one parallel task per missing top-level field.

        Each task writes a patch file:
          artifacts/{artifact_name}.{field}.patch.json
        containing {"field": "<name>", "value": <generated_content>}.
        The patch files are later merged with the partial artifact by
        _merge_field_patches().
        """
        artifacts_dir = workspace / "artifacts"

        schema_section = ""
        from orchestrator.models import ARTIFACT_MODELS  # noqa: PLC0415
        model_cls = ARTIFACT_MODELS.get(artifact_name)
        if model_cls:
            try:
                schema_json = json.dumps(model_cls.model_json_schema(), indent=2)
                if len(schema_json) <= 3000:
                    schema_section = (
                        f"\n### Required Schema for {artifact_name}\n"
                        f"```json\n{schema_json}\n```\n"
                    )
            except Exception:
                pass

        try:
            raw = partial_path.read_text()
            if len(raw) > 6000:
                partial_inline = (
                    f"(File is {len(raw)} bytes — use the Read tool to read "
                    f"{partial_path} for full context)"
                )
            else:
                partial_inline = f"```json\n{raw}\n```"
        except OSError:
            partial_inline = "(Partial content unavailable)"

        tasks: list[WorkflowTaskState] = []
        for field in missing_fields:
            patch_path = artifacts_dir / f"{artifact_name}.{field}.patch.json"
            tasks.append(WorkflowTaskState(
                task_id=f"FIELD-PATCH-{artifact_name.upper()}-{field.upper()}",
                workflow_step=step.name,
                description=(
                    f"TARGETED FIELD GENERATION — produce the `{field}` section "
                    f"for {artifact_name}.json\n\n"
                    f"An artifact was produced but is missing the required top-level "
                    f"field `{field}`. Your job is to generate ONLY this field.\n\n"
                    f"## Existing (Partial) Artifact\n\n{partial_inline}\n\n"
                    f"{schema_section}\n"
                    f"## Instructions\n\n"
                    f"1. Study the partial artifact for context.\n"
                    f"2. Generate a complete, schema-compliant value for the `{field}` field.\n"
                    f"3. Write a JSON patch file to exactly this path:\n"
                    f"   {patch_path}\n"
                    f"   The file must contain:\n"
                    f'   {{"field": "{field}", "value": <your generated content>}}\n\n'
                    f"4. Use the Read tool after writing to verify the file exists.\n"
                    f"5. Do NOT modify {artifact_name}.json — write only the patch file."
                ),
                assigned_role=step.agent_role,
                dependencies=[],
                expected_outputs=[],  # Patch files checked separately
                override_max_turns=20,
            ))
        return tasks

    def _merge_field_patches(
        self,
        artifact_name: str,
        partial_path: Path,
        field_patch_pairs: list[tuple[str, Path]],
        workspace: Path,
    ) -> bool:
        """Merge patch files into the partial artifact and write to the final path.

        Returns True if at least one field was successfully patched.
        """
        try:
            base: dict = json.loads(partial_path.read_text())
        except (OSError, json.JSONDecodeError):
            base = {}

        patched: list[str] = []
        for field_name, patch_path in field_patch_pairs:
            try:
                patch = json.loads(patch_path.read_text())
                # Support {"field": "name", "value": ...} or {"field_name": ...} directly
                if "value" in patch:
                    base[field_name] = patch["value"]
                    patched.append(field_name)
                elif field_name in patch:
                    base[field_name] = patch[field_name]
                    patched.append(field_name)
                else:
                    logger.warning(
                        "Patch file for %s/%s has unexpected structure — skipping",
                        artifact_name,
                        field_name,
                    )
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Could not read patch for %s.%s: %s", artifact_name, field_name, exc)

        if not patched:
            return False

        output_path = workspace / "artifacts" / f"{artifact_name}.json"
        output_path.write_text(json.dumps(base, indent=2))
        logger.info(
            "Merged %d field patch(es) into %s.json: %s",
            len(patched), artifact_name, patched,
        )
        return True

    async def _attempt_parallel_field_repair(
        self,
        step: WorkflowStepDefinition,
        invalid_artifacts: dict[str, list[str]],
        workspace: Path,
    ) -> bool:
        """Spawn parallel agents for each missing top-level field, then merge.

        Returns True if the merge produced an updated artifact (validation
        is re-run by the caller; a True return does not guarantee validity).
        """
        missing_by_artifact = _extract_missing_fields(invalid_artifacts)
        if not missing_by_artifact:
            return False

        all_repair_tasks: list[WorkflowTaskState] = []
        # (artifact_name, field_name, patch_path)
        patch_registry: list[tuple[str, str, Path]] = []

        for artifact_name, missing_fields in missing_by_artifact.items():
            partial_path = self._save_partial_artifact(artifact_name, workspace)
            if not partial_path:
                logger.warning(
                    "No partial artifact on disk for %s — skipping field repair", artifact_name
                )
                continue
            logger.info(
                "Saved partial artifact for %s → %s. "
                "Spawning %d field repair agent(s): %s",
                artifact_name, partial_path.name, len(missing_fields), missing_fields,
            )
            field_tasks = self._create_field_repair_tasks(
                step, artifact_name, partial_path, missing_fields, workspace
            )
            artifacts_dir = workspace / "artifacts"
            for task, field in zip(field_tasks, missing_fields):
                patch_path = artifacts_dir / f"{artifact_name}.{field}.patch.json"
                all_repair_tasks.append(task)
                patch_registry.append((artifact_name, field, patch_path))

        if not all_repair_tasks:
            return False

        # Execute all field repair tasks — use DAG execution for parallelism
        try:
            await self._execute_tasks_dag(step, all_repair_tasks, workspace)
        finally:
            await self._stop_knowledge_watcher()

        # Merge patches back into artifacts
        from collections import defaultdict  # noqa: PLC0415
        patches_by_artifact: dict[str, list[tuple[str, Path]]] = defaultdict(list)
        for artifact_name, field_name, patch_path in patch_registry:
            patches_by_artifact[artifact_name].append((field_name, patch_path))

        any_merged = False
        for artifact_name, field_patch_pairs in patches_by_artifact.items():
            partial_path = workspace / "artifacts" / f"{artifact_name}.partial.json"
            if self._merge_field_patches(artifact_name, partial_path, field_patch_pairs, workspace):
                any_merged = True

        return any_merged

    def _create_validation_repair_tasks(
        self,
        step: WorkflowStepDefinition,
        invalid_artifacts: dict[str, list[str]],
        workspace: Path,
        *,
        escalate: bool = False,
    ) -> list[WorkflowTaskState]:
        """Create tasks to fix artifacts that failed schema/Pydantic validation.

        Phase 2 optimization: Batches multiple invalid artifacts into single tasks
        to reduce serial repair attempts. For N artifacts, creates ceil(N/3) tasks
        instead of N tasks, reducing repair time from N×30s to ceil(N/3)×30s.
        """
        artifacts_dir = workspace / "artifacts"
        repair_tasks: list[WorkflowTaskState] = []

        # Phase 2: Batch artifacts in groups of up to 3 to reduce task count
        artifact_items = list(invalid_artifacts.items())
        batch_size = 3
        batches = [
            artifact_items[i : i + batch_size]
            for i in range(0, len(artifact_items), batch_size)
        ]

        for batch_idx, batch in enumerate(batches, 1):
            artifact_names = [name for name, _ in batch]
            batch_artifact_ids = ", ".join(artifact_names)

            # Build detailed error listing for all artifacts in this batch
            error_details = []
            for artifact_name, errors in batch:
                error_list = "\n".join(f"  - {e}" for e in errors)
                error_details.append(f"**{artifact_name}.json:**\n{error_list}")
            error_details_str = "\n\n".join(error_details)

            # Gather current content and schemas for all artifacts in batch
            batch_context = []
            for artifact_name, _ in batch:
                artifact_path = artifacts_dir / f"{artifact_name}.json"
                current_content = ""
                try:
                    raw = artifact_path.read_text()
                    # Use a larger window; for very large files instruct the agent
                    # to Read the file directly rather than working from a truncated copy.
                    if len(raw) > 8000:
                        current_content = (
                            f"(File is {len(raw)} bytes — too large to inline. "
                            f"Use the Read tool to read the full file at {artifact_path} "
                            f"before making any edits.)"
                        )
                    else:
                        current_content = raw
                except OSError:
                    pass

                # Inject schema
                schema_section = ""
                from orchestrator.models import ARTIFACT_MODELS
                model_cls = ARTIFACT_MODELS.get(artifact_name)
                if model_cls:
                    try:
                        schema_json = json.dumps(model_cls.model_json_schema(), indent=2)
                        if len(schema_json) <= 2000:
                            schema_section = (
                                f"\n### {artifact_name} — Required JSON Schema\n"
                                f"```json\n{schema_json}\n```\n"
                            )
                    except Exception:
                        pass

                batch_context.append(
                    f"### {artifact_name}.json\n\n"
                    f"**Current content:**\n```json\n{current_content}\n```\n"
                    f"{schema_section}"
                )

            batch_context_str = "\n".join(batch_context)

            description = (
                f"BATCH ARTIFACT REPAIR — fix validation errors in multiple files (batch {batch_idx}):\n\n"
                f"Files to repair: {batch_artifact_ids}\n\n"
                f"## Validation Errors\n\n{error_details_str}\n\n"
                f"## Current Content & Schemas\n\n{batch_context_str}\n\n"
                f"## Instructions\n\n"
                f"1. Read each file listed above\n"
                f"2. Fix ALL the validation errors for each artifact\n"
                f"3. Write EACH corrected artifact back to its EXACT path\n"
                f"4. Use snake_case for all JSON keys\n"
                f"5. After writing, Read each file to verify it exists and is valid\n\n"
                f"Repair ALL {len(artifact_names)} artifact(s) in this batch."
            )

            # Determine role (use original task's role or step's agent role)
            role = step.agent_role

            repair_tasks.append(WorkflowTaskState(
                task_id=f"ARTIFACT-REPAIR-BATCH-{batch_idx}",
                workflow_step=step.name,
                description=description,
                assigned_role=role,
                dependencies=[],
                expected_outputs=artifact_names,
                override_max_turns=min(20, 5 + len(artifact_names) * 3),  # More turns for batch
            ))

        return repair_tasks

    def _create_validation_repair_tasks_sequential(
        self,
        step: WorkflowStepDefinition,
        invalid_artifacts: dict[str, list[str]],
        workspace: Path,
        *,
        escalate: bool = False,
    ) -> list[WorkflowTaskState]:
        """Create individual tasks to fix artifacts (pre-optimization version).

        Kept for compatibility but _create_validation_repair_tasks() now batches artifacts.
        """
        artifacts_dir = workspace / "artifacts"
        repair_tasks: list[WorkflowTaskState] = []

        for artifact_name, errors in invalid_artifacts.items():
            artifact_path = artifacts_dir / f"{artifact_name}.json"

            current_content = ""
            try:
                raw = artifact_path.read_text()
                current_content = raw[:8000] + "..." if len(raw) > 8000 else raw
            except OSError:
                pass

            error_list = "\n".join(f"- {e}" for e in errors)

            # Inject schema for guidance
            schema_section = ""
            from orchestrator.models import ARTIFACT_MODELS
            model_cls = ARTIFACT_MODELS.get(artifact_name)
            if model_cls:
                try:
                    schema_json = json.dumps(model_cls.model_json_schema(), indent=2)
                    if len(schema_json) <= 4000:
                        schema_section = (
                            f"\n### Required JSON Schema\n"
                            f"```json\n{schema_json}\n```\n"
                        )
                except Exception:
                    pass

            description = (
                f"ARTIFACT REPAIR TASK — fix validation errors in:\n\n"
                f"  {artifact_path}\n\n"
                f"The file exists but has these validation errors:\n{error_list}\n\n"
                f"Current content:\n```json\n{current_content}\n```\n"
                f"{schema_section}\n"
                f"Use snake_case for all JSON keys (e.g. 'test_results', NOT 'testResults').\n"
                f"Read the file, fix ALL the validation errors listed above, "
                f"and Write the corrected JSON back to the SAME path.\n"
                f"Then Read the file again to verify it was written correctly."
            )

            repair_tasks.append(WorkflowTaskState(
                task_id=f"ARTIFACT-REPAIR-{artifact_name}",
                workflow_step=step.name,
                description=description,
                assigned_role=step.agent_role,
                dependencies=[],
                expected_outputs=[artifact_name],
                override_max_turns=15,
            ))

        return repair_tasks

    def _build_artifact_error_context(
        self,
        missing: list[str],
        invalid: dict[str, list[str]],
    ) -> str:
        """Build error context string to append to task descriptions for full-step retry."""
        parts = ["--- ARTIFACT ERROR CONTEXT (from previous attempt) ---"]
        if missing:
            parts.append(f"Missing artifacts (not written to disk): {', '.join(f'{a}.json' for a in missing)}")
        for name, errors in invalid.items():
            parts.append(f"Artifact '{name}.json' validation errors:\n" + "\n".join(f"  - {e}" for e in errors))
        parts.append(
            "IMPORTANT: You MUST use the Write tool to create each artifact file at the exact path. "
            "Use snake_case for all JSON keys. After writing, use Read to verify the file exists."
        )
        return "\n\n".join(parts)

    async def _execute_step_tasks(
        self,
        step: WorkflowStepDefinition,
        tasks: list[WorkflowTaskState],
    ) -> bool:
        """Execute tasks within a step. Returns True if all succeeded."""
        workspace = Path(self.state.workspace_dir)

        if step.parallel and len(tasks) > 1:
            return await self._execute_tasks_dag(step, tasks, workspace)
        else:
            return await self._execute_tasks_sequential(step, tasks, workspace)

    async def _execute_tasks_dag(
        self,
        step: WorkflowStepDefinition,
        tasks: list[WorkflowTaskState],
        workspace: Path,
    ) -> bool:
        """Execute tasks respecting their dependency graph (Phase 3 optimization).

        Uses dynamic scheduling (TaskScheduler) to start tasks as soon as their
        dependencies complete, rather than processing fixed dependency waves.
        This reduces idle time when tasks have heterogeneous execution times.

        Phase 3 optimization: Expected to save 10-150 seconds per pipeline.
        """
        # Log initial dependency structure for debugging
        waves = _compute_dependency_waves(tasks)
        logger.info(f"Dependency analysis: {len(tasks)} tasks in {len(waves)} wave(s)")
        for wave_num, wave in enumerate(waves, 1):
            wave_ids = [t.task_id for t in wave]
            logger.info(f"  Wave {wave_num}: {wave_ids} ({len(wave)} parallel)")

        # Create async callback for executing a single task
        async def execute_task_fn(task: WorkflowTaskState) -> Any:
            """Execute a single task with full agent invocation, retry, and state management."""
            # Skip already-completed tasks (partial step resume)
            if task.status == TaskStatus.COMPLETED:
                logger.info(f"Skipping {task.task_id} (already completed)")
                return {"skipped": True}

            # Check for user interruption
            if await self._check_interrupt("task_execution"):
                raise KeyboardInterrupt("User interrupted task execution")

            # Check budget before proceeding
            if self.run_logger and self.config.max_budget_usd:
                budget_status = self.run_logger.check_budget(self.config.max_budget_usd)
                if budget_status == "exceeded":
                    raise RuntimeError("Budget exceeded — aborting task")

            # Execute task using the standard single-task execution flow (with retries)
            await self._execute_single_task(step, task, workspace)
            self._checkpoint_state()
            self.progress.on_task_complete()

            # Return task status for logging
            return {
                "task_id": task.task_id,
                "status": task.status.value,
                "success": task.status == TaskStatus.COMPLETED,
            }

        # Create async callback for knowledge rebuilding
        async def knowledge_rebuild_fn() -> None:
            """Rebuild knowledge index to make symbols discoverable by later tasks."""
            if not (
                self.config.knowledge.enabled
                and self.config.knowledge_context
                and self.config.knowledge_context.mcp_configured
            ):
                return

            logger.info("Rebuilding knowledge index...")
            try:
                # Rebuild Graphify first so AICoder's Phase 8.5 picks up fresh graph
                if self.config.graphify.enabled:
                    await build_graphify(
                        project_root=self.project_root,
                        graphify_path=self.config.graphify.graphify_path,
                        timeout_seconds=self.config.graphify.build_timeout_seconds,
                        skip_if_fresh_minutes=0,
                        output_dir=self.config.graphify.output_dir,
                    )

                result = await build_knowledge(
                    project_root=self.project_root,
                    aicoder_path=self.config.knowledge.aicoder_path,
                    timeout_seconds=self.config.knowledge.build_timeout_seconds,
                    skip_if_fresh_minutes=0,
                    richness=self.config.knowledge.richness,
                    skip_vectors=False,
                    skip_features=False,
                    embedding_model=self.config.knowledge.embedding_model,
                )
                if result.success and self.config.knowledge.inject_brief:
                    brief = synthesize_brief(
                        result.knowledge_root,
                        max_files=self.config.knowledge.brief_max_files,
                        max_symbols=self.config.knowledge.brief_max_symbols,
                    )
                    self.config.knowledge_context.brief = brief
                    self.config.knowledge_context.file_count = result.file_count
                    logger.info(
                        f"Knowledge rebuilt: {result.file_count} files in {result.build_time_ms:.0f}ms"
                    )
                elif not result.success:
                    logger.warning(f"Knowledge rebuild failed: {result.error}")
            except Exception as e:
                logger.warning(f"Knowledge rebuild error (non-fatal): {e}")

        # Create scheduler and execute all tasks dynamically
        logger.info("Starting dynamic task scheduling (TaskScheduler)...")
        scheduler = TaskScheduler(
            tasks=tasks,
            partition_fn=self._partition_by_file_conflicts,
            execute_task_fn=execute_task_fn,
            knowledge_rebuild_fn=knowledge_rebuild_fn,
        )

        try:
            results = await scheduler.schedule_all()
            logger.info(f"Task scheduling completed: {len(results)} tasks executed")
        except RuntimeError as e:
            # Deadlock or critical error in dependency graph
            logger.error(f"Task scheduling failed: {e}")
            return False
        except KeyboardInterrupt:
            # User interrupted during task execution
            logger.info("Task execution interrupted by user")
            return False

        # Check for any failed tasks and mark downstream tasks as blocked
        failed_tasks = [t for t in tasks if t.status == TaskStatus.FAILED]
        if failed_tasks:
            failed_ids = [t.task_id for t in failed_tasks]
            logger.error(f"Task execution failed: {len(failed_ids)} failed tasks: {failed_ids}")

            # Mark downstream tasks as blocked
            failed_ids_set = {t.task_id for t in failed_tasks}
            for task in tasks:
                if task.status != TaskStatus.FAILED and set(task.dependencies) & failed_ids_set:
                    task.status = TaskStatus.BLOCKED
                    task.error = "Blocked by failed dependency"

            return False

        # Verify all tasks completed
        return all(t.status == TaskStatus.COMPLETED for t in tasks)

    async def _execute_tasks_sequential(
        self,
        step: WorkflowStepDefinition,
        tasks: list[WorkflowTaskState],
        workspace: Path,
    ) -> bool:
        """Execute tasks one by one."""
        for task in tasks:
            # Interrupt checkpoint: between sequential tasks
            if await self._check_interrupt("between_tasks"):
                return False

            await self._execute_single_task(step, task, workspace)
            self._checkpoint_state()
            self.progress.on_task_complete()
            if task.status == TaskStatus.FAILED:
                return False
        return True

    async def _execute_single_task(
        self,
        step: WorkflowStepDefinition,
        task: WorkflowTaskState,
        workspace: Path,
    ) -> None:
        """Execute a single task with retry logic."""
        # Skip already-completed tasks (partial step resume)
        if task.status == TaskStatus.COMPLETED:
            logger.info(f"Skipping {task.task_id} (already completed in prior run)")
            return

        task.status = TaskStatus.IN_PROGRESS
        task.started_at = datetime.now(timezone.utc)

        agent_name = role_to_legacy_agent_name(task.assigned_role)
        agent_config = self.config.agents.get(agent_name)

        if agent_config is None:
            fallback_name = role_to_legacy_agent_name(step.agent_role)
            agent_config = self.config.agents.get(fallback_name)

        model = agent_config.model if agent_config else ModelTier.SONNET
        max_turns = agent_config.max_turns if agent_config else 40
        escalation_model = agent_config.escalation_model if agent_config else None

        # Complexity-aware model routing: use the architect's estimated_complexity
        # to shift the model tier per task rather than running every task at the
        # same flat config level.
        #
        # high complexity  → use escalation_model upfront (don't wait for a retry)
        # low complexity   → downgrade one tier to save cost, unless the routing
        #                    mode explicitly wants high quality everywhere
        _routing_mode = self.config.routing_mode
        _quality_locked = _routing_mode in (RoutingMode.OVERKILL.value, RoutingMode.SUPERSONNET.value)
        if task.estimated_complexity is Complexity.HIGH and escalation_model:
            logger.info(
                f"Proactively escalating {task.task_id} to {escalation_model.value} "
                f"(estimated_complexity=high)"
            )
            model = escalation_model
        elif task.estimated_complexity is Complexity.LOW and not _quality_locked:
            downgraded = _downgrade_model_tier(model)
            if downgraded != model:
                logger.info(
                    f"Downgrading {task.task_id} from {model.value} to {downgraded.value} "
                    f"(estimated_complexity=low)"
                )
                model = downgraded

        prompt = self._build_task_prompt(step, task, workspace)

        result = None
        remaining_attempts = max(1, step.max_retries + 1 - task.retry_count)
        for attempt in range(remaining_attempts):
            if self.run_logger and self.config.max_budget_usd:
                budget_status = self.run_logger.check_budget(self.config.max_budget_usd)
                if budget_status == "exceeded":
                    task.status = TaskStatus.FAILED
                    task.error = "Budget exceeded"
                    logger.error(f"Budget exceeded — stopping task {task.task_id}")
                    return
                if budget_status == "warning":
                    logger.warning(f"Budget at 80%+ (${self.run_logger.cumulative_cost_usd:.2f}/${self.config.max_budget_usd:.2f})")

            if task.session_id:
                logger.info(
                    f"Resuming conversation {task.session_id[:12]}... for {task.task_id}"
                )

            mcp_for_role = self._mcp_servers_for_role(task.assigned_role.value)
            has_stitch = bool(mcp_for_role and "stitch" in mcp_for_role)

            if self.run_logger:
                self.run_logger.log_event("task_invoke", {
                    "task_id": task.task_id,
                    "step": step.name,
                    "agent": agent_name,
                    "role": task.assigned_role.value,
                    "model": model.value,
                    "attempt": attempt + 1,
                    "resuming_session": task.session_id,
                    "stitch_enabled": has_stitch,
                })

            invocation = AgentInvocation(
                agent_name=agent_name,
                prompt=prompt,
                model=model,
                max_turns=max_turns,
                workspace_dir=str(workspace),
                project_root=str(self.project_root),
                mcp_servers=mcp_for_role,
                resume_session_id=task.session_id,  # Resume prior conversation if available
            )

            if self.confirm_callback:
                confirmed = self.confirm_callback(invocation)
                if confirmed is None:
                    raise KeyboardInterrupt("User aborted at confirmation")
                invocation = confirmed

            result = await invoke_agent(invocation, run_state=self.state)

            # Persist conversation ID for crash recovery / resumption.
            # Captured even on failure so we can resume the conversation on retry.
            if result.session_id:
                task.session_id = result.session_id

            if self.run_logger:
                self.run_logger.log_event("task_result", {
                    "task_id": task.task_id,
                    "success": result.success,
                    "cost_usd": result.cost_usd,
                    "attempt": attempt + 1,
                })

            self.state.total_cost_usd += result.cost_usd
            # Per-task cost tracking for crash recovery
            task.cost_usd += result.cost_usd
            task.input_tokens += result.input_tokens
            task.output_tokens += result.output_tokens

            if result.success:
                # Run dynamic spawn loop if enabled
                result = await self._run_spawn_loop_for_task(
                    task, step, result, agent_name, model, max_turns,
                    str(workspace),
                )
                self._apply_result(task, result)

                # Post-task research extraction (populate research cache from artifacts)
                if (
                    task.status == TaskStatus.COMPLETED
                    and self.config.research_cache.enabled
                    and self.config.research_cache.auto_extract
                    and self.config.research_cache_context
                    and self.config.research_cache_context.mcp_configured
                ):
                    project_root = self.project_root or Path.cwd()
                    global_dir = Path(self.config.research_cache.global_dir).expanduser()
                    local_dir = project_root / self.config.research_cache.local_dir
                    # Map role to artifact stem
                    role_to_artifact = {
                        "architect": "architecture",
                        "principal_engineer": "engineering_plan",
                        "market_researcher": "market_research",
                        "competitor_researcher": "competitor_research",
                        "security_engineer": "threat_model",
                        "caching_engineer": "benchmark_report",
                    }
                    phase_name = task.assigned_role.value if hasattr(task.assigned_role, "value") else str(task.assigned_role)
                    artifact_stem = role_to_artifact.get(phase_name, phase_name)
                    artifact_path = workspace / "artifacts" / f"{artifact_stem}.json"
                    if artifact_path.exists():
                        rc_cache = ResearchCache()
                        extracted = extract_research_from_artifact(
                            artifact_path, phase_name, self.state.run_id
                        )
                        for entry in extracted:
                            try:
                                save_entry(
                                    rc_cache,
                                    entry,
                                    global_dir=global_dir,
                                    local_dir=local_dir,
                                    max_entries=self.config.research_cache.max_entries,
                                )
                            except Exception as e:
                                logger.debug(f"Failed to save research entry: {e}")

                return

            # If interrupted by SIGINT, don't retry — mark as interrupted and bail
            if result.error and "SIGINT" in result.error:
                task.status = TaskStatus.FAILED
                task.error = "Interrupted by user"
                logger.info(f"Task {task.task_id} interrupted by user — will not retry")
                return

            task.retry_count += 1
            is_infra_failure = result.error_code == "INFRA_ERROR"
            logger.warning(
                f"Task {task.task_id} failed (attempt {attempt + 1})"
                f"{' [infra]' if is_infra_failure else ''}: {result.error}"
            )

            if is_infra_failure:
                # SDK/MCP crash — the agent never ran. Don't append "fix the issues"
                # context (there's nothing to fix). Wait briefly to let MCP server
                # recover before the next attempt.
                logger.info(f"Infrastructure failure for {task.task_id} — waiting 3s before retry")
                await asyncio.sleep(3)
            else:
                # Append validation/failure errors to the retry prompt so the
                # agent can address them on the next attempt (REV-205).
                error_detail = result.error or "Unknown error"
                prompt = (
                    f"{prompt}\n\n"
                    f"--- RETRY (attempt {task.retry_count + 1}) ---\n"
                    f"Your previous attempt failed with the following error:\n"
                    f"{error_detail}\n"
                    f"Please fix the issues described above and try again."
                )

            if escalation_model and model != escalation_model:
                logger.info(f"Escalating model to {escalation_model.value}")
                model = escalation_model

        task.status = TaskStatus.FAILED
        task.error = result.error if result else "Max retries exceeded"

    def _apply_result(self, task: WorkflowTaskState, result: AgentResult) -> None:
        """Apply an agent result to a task state."""
        if result.success:
            task.status = TaskStatus.COMPLETED
            task.completed_at = datetime.now(timezone.utc)
        else:
            task.status = TaskStatus.FAILED
            task.error = result.error
        # Store output for artifact rescue (cleared after step completes)
        if result.output:
            self._task_outputs[task.task_id] = result.output
        if result.written_files:
            self._task_written_files.extend(result.written_files)

    async def _run_spawn_loop_for_task(
        self,
        task: WorkflowTaskState,
        step: WorkflowStepDefinition,
        result: AgentResult,
        agent_name: str,
        model: ModelTier,
        max_turns: int,
        workspace_dir: str,
    ) -> AgentResult:
        """Run the dynamic spawn loop for a task if spawn requests are detected."""
        spawn_config = self.config.spawn
        if not spawn_config.enabled:
            return result

        from orchestrator.spawning import run_spawn_loop

        parent_role = task.assigned_role.value
        final_result, rounds = await run_spawn_loop(
            initial_result=result,
            agent_name=agent_name,
            parent_role=parent_role,
            original_prompt="",  # not needed for continuation
            config=spawn_config,
            model=model,
            max_turns=max_turns,
            workspace_dir=workspace_dir,
            project_root=str(self.project_root),
            max_concurrent=self.config.max_concurrent_agents,
            agents_config=self.config.agents,
            run_logger=self.run_logger,
            mcp_servers=self._mcp_servers_for_role(parent_role),
        )

        # Record spawn history in run state
        for round_summary in rounds:
            for req, sr in zip(round_summary.requests, round_summary.results):
                self.state.spawn_history.append(SpawnRecord(
                    parent_step=step.name,
                    parent_role=parent_role,
                    round_number=round_summary.round_number,
                    spawned_role=sr.role,
                    reason=sr.reason,
                    success=sr.success,
                    cost_usd=sr.cost_usd,
                ))

        # Update state cost tracking (spawn costs are already in final_result)
        return final_result

    async def _check_interrupt(self, context: str) -> bool:
        """Check for interrupt at a safe boundary. Returns True if pipeline should stop."""
        if not self.interrupt_manager or not self.interrupt_manager.should_interrupt():
            return False

        from orchestrator.interruption import handle_interruption

        result = await handle_interruption(
            state=self.state,
            config=self.config,
            interrupt_manager=self.interrupt_manager,
            run_logger=self.run_logger,
            project_root=self.project_root,
            context=context,
        )
        return result == "abort"

    async def _start_knowledge_watcher(self) -> None:
        """Start the file-change knowledge watcher for implementation steps."""
        if self._knowledge_watcher is not None and self._knowledge_watcher.alive:
            return  # Already running

        if self._knowledge_watcher is not None and self._knowledge_watcher.failed:
            logger.warning(
                f"Knowledge watcher had died ({self._knowledge_watcher.failure_error}), restarting"
            )
            self._knowledge_watcher = None

        self._knowledge_watcher = KnowledgeWatcher(
            project_root=self.project_root,
            aicoder_path=self.config.knowledge.aicoder_path,
            build_timeout_seconds=self.config.knowledge.build_timeout_seconds,
            debounce_seconds=self.config.knowledge.watcher_debounce_seconds,
            brief_max_files=self.config.knowledge.brief_max_files,
            brief_max_symbols=self.config.knowledge.brief_max_symbols,
            inject_brief=self.config.knowledge.inject_brief,
            knowledge_context=self.config.knowledge_context,
            richness=self.config.knowledge.richness,
            skip_vectors=self.config.knowledge.skip_vectors,
            skip_features=self.config.knowledge.skip_features,
            embedding_model=self.config.knowledge.embedding_model,
        )
        await self._knowledge_watcher.start()

    async def _stop_knowledge_watcher(self) -> None:
        """Stop the file-change knowledge watcher if running."""
        if self._knowledge_watcher is None:
            return

        if self._knowledge_watcher.failed:
            logger.warning(
                f"Knowledge watcher had died during execution: "
                f"{self._knowledge_watcher.failure_error}"
            )

        await self._knowledge_watcher.stop()
        if self._knowledge_watcher.rebuild_count > 0:
            logger.info(
                f"Knowledge watcher performed {self._knowledge_watcher.rebuild_count} "
                f"incremental rebuild(s) during step execution"
            )
        self._knowledge_watcher = None

    async def _refresh_knowledge(self, step_name: str) -> None:
        """Re-index knowledge base after code-modifying steps.

        Triggered after Implementation or similar steps so that QA, review,
        and downstream agents see the freshly written code in the knowledge base.
        """
        if not self.config.knowledge.enabled:
            return

        # Steps after which re-indexing is valuable
        _REINDEX_AFTER = {"implementation", "engineer"}
        if step_name.lower() not in _REINDEX_AFTER:
            return

        # Rebuild Graphify first so AICoder's Phase 8.5 picks up fresh graph data
        if self.config.graphify.enabled:
            try:
                await build_graphify(
                    project_root=self.project_root,
                    graphify_path=self.config.graphify.graphify_path,
                    timeout_seconds=self.config.graphify.build_timeout_seconds,
                    skip_if_fresh_minutes=0,
                    output_dir=self.config.graphify.output_dir,
                )
            except Exception as ge:
                logger.debug("Graphify rebuild error (non-fatal): %s", ge)

        logger.info(f"Re-indexing knowledge base after '{step_name}' step...")
        result = await build_knowledge(
            project_root=self.project_root,
            aicoder_path=self.config.knowledge.aicoder_path,
            timeout_seconds=self.config.knowledge.build_timeout_seconds,
            skip_if_fresh_minutes=0,  # Force rebuild — code just changed
            richness=self.config.knowledge.richness,
            skip_vectors=self.config.knowledge.skip_vectors,
            skip_features=self.config.knowledge.skip_features,
            embedding_model=self.config.knowledge.embedding_model,
        )
        if result.success:
            if self.config.knowledge.inject_brief:
                brief = synthesize_brief(
                    result.knowledge_root,
                    max_files=self.config.knowledge.brief_max_files,
                    max_symbols=self.config.knowledge.brief_max_symbols,
                )
                if self.config.knowledge_context:
                    self.config.knowledge_context.brief = brief
                    self.config.knowledge_context.file_count = result.file_count
            logger.info(
                f"Knowledge re-indexed: {result.file_count} files in {result.build_time_ms:.0f}ms"
            )
        else:
            logger.warning(f"Knowledge re-index failed: {result.error}")

    def _seed_feature_request_artifact(self) -> None:
        """Write the feature_request string as a JSON artifact so steps can reference it."""
        workspace = Path(self.state.workspace_dir)
        fr_path = workspace / "artifacts" / "feature_request.json"
        if not fr_path.exists():
            self._write_artifact(
                workspace,
                "feature_request",
                {"feature_request": self.state.feature_request},
                agent="orchestrator",
            )

    def _validate_step_inputs(self, step: WorkflowStepDefinition) -> list[str]:
        """Check that all required input artifacts exist.

        Returns a list of missing artifact names (empty if all present).
        """
        workspace = Path(self.state.workspace_dir)
        missing: list[str] = []
        for artifact_name in step.inputs:
            artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
            if not artifact_path.exists():
                logger.warning(f"Missing required input: {artifact_path}")
                missing.append(artifact_name)
        return missing

    async def _auto_generate_prd(self) -> bool:
        """Auto-generate a PRD via the PM agent when it's missing.

        Returns True if the PRD was successfully created.
        """
        from orchestrator.phases import PROMPT_BUILDERS
        from orchestrator.roles import role_to_legacy_agent_name

        workspace = Path(self.state.workspace_dir)
        logger.info("PRD artifact missing — auto-generating via PM agent...")

        phase_key = "auto_prd"
        self.state.phases[phase_key] = PhaseState(status=PhaseStatus.RUNNING)

        builder = PROMPT_BUILDERS.get(AgentRole.PRODUCT_MANAGER)
        if builder:
            prompt = builder(
                feature_request=self.state.feature_request,
                workspace=workspace,
                config=self.config,
            )
        else:
            artifacts_dir = workspace / "artifacts"
            prompt = (
                f"You are the Product Manager.\n\n"
                f"## Feature Request\n\n{self.state.feature_request}\n\n"
                f"## Output\n\nWrite your PRD to {artifacts_dir}/prd.json\n"
            )

        agent_name = role_to_legacy_agent_name(AgentRole.PRODUCT_MANAGER)
        agent_config = self.config.agents.get(agent_name)
        model = agent_config.model if agent_config else ModelTier.SONNET

        invocation = AgentInvocation(
            agent_name=agent_name,
            prompt=prompt,
            model=model,
            max_turns=agent_config.max_turns if agent_config else 40,
            workspace_dir=str(workspace),
            project_root=str(self.project_root),
            mcp_servers=self._mcp_servers,
        )

        if self.dry_run:
            logger.info("[DRY RUN] Would auto-generate PRD via PM agent")
            self.state.phases[phase_key].status = PhaseStatus.COMPLETED
            return True

        result = await invoke_agent(invocation, run_state=self.state)
        self.state.total_cost_usd += result.cost_usd
        self.state.total_input_tokens += result.input_tokens
        self.state.total_output_tokens += result.output_tokens

        if self.run_logger:
            self.run_logger.log_event("auto_prd", {
                "success": result.success,
                "cost_usd": result.cost_usd,
            })

        prd_path = workspace / "artifacts" / "prd.json"
        if result.success and prd_path.exists():
            # Validate the generated PRD
            validation = validate_artifact_file(prd_path, "prd")
            if validation.valid:
                self.state.phases[phase_key].status = PhaseStatus.COMPLETED
                self.state.phases[phase_key].cost_usd = result.cost_usd
                logger.info("PRD auto-generated successfully")
                return True
            else:
                logger.warning(f"Auto-generated PRD failed validation: {validation.errors}")

        self.state.phases[phase_key].status = PhaseStatus.FAILED
        self.state.phases[phase_key].error = result.error or "PRD not created"
        logger.error("Failed to auto-generate PRD")
        return False

    def _create_tasks_for_step(self, step: WorkflowStepDefinition) -> list[WorkflowTaskState]:
        """Convert a workflow step into one or more tasks.

        For parallel steps, loads tasks.json and creates one WorkflowTaskState
        per entry whose assigned_role is in _IMPLEMENTATION_ROLES. Each task
        gets its own agent invocation, enabling true parallelism.

        When the workflow has multiple parallel steps with different agent
        roles (e.g. Backend Implementation, Frontend Implementation), each
        step only claims tasks whose assigned_role resolves to that step's
        agent_role — preventing the same task from being duplicated across
        every parallel step.  If only one parallel step exists, all
        implementation tasks are assigned to it (backward-compatible).
        """
        workspace = Path(self.state.workspace_dir)
        existing_count = len(self.state.workflow_tasks)

        if step.parallel:
            tasks_path = workspace / "artifacts" / "tasks.json"
            if tasks_path.exists():
                with open(tasks_path) as f:
                    data = json.load(f)
                task_list = data.get("tasks", [])

                # Determine whether to filter tasks by role: if the workflow
                # has multiple parallel steps, each one should only take tasks
                # that match its agent_role.  Unclaimed tasks (whose role
                # doesn't match any parallel step) are assigned to the first
                # parallel step so they aren't silently dropped.
                parallel_steps = [s for s in self.workflow.steps if s.parallel]
                filter_by_role = len(parallel_steps) > 1
                parallel_roles = {s.agent_role for s in parallel_steps} if filter_by_role else set()
                is_first_parallel = filter_by_role and parallel_steps[0].name == step.name

                result = []
                for i, t in enumerate(task_list):
                    role_str = t.get("assigned_role", "engineer")
                    if role_str not in _IMPLEMENTATION_ROLES:
                        continue
                    agent_role = _ROLE_STRING_TO_ENUM.get(role_str, step.agent_role)
                    if filter_by_role:
                        if agent_role == step.agent_role:
                            pass  # exact match — claim this task
                        elif agent_role not in parallel_roles and is_first_parallel:
                            pass  # unclaimed by any step — first step picks it up
                        else:
                            continue
                    # Parse stitch_screens from task data (TPM embeds these for frontend tasks)
                    raw_screens = t.get("stitch_screens", [])
                    from orchestrator.models import StitchScreen
                    stitch_screens = []
                    for s in raw_screens:
                        if isinstance(s, dict) and "name" in s and "screen_id" in s:
                            stitch_screens.append(StitchScreen(name=s["name"], screen_id=s["screen_id"]))

                    raw_complexity = t.get("estimated_complexity", "medium")
                    try:
                        complexity = Complexity(raw_complexity)
                    except ValueError:
                        complexity = Complexity.MEDIUM

                    result.append(WorkflowTaskState(
                        task_id=t.get("task_id", f"TASK-{existing_count + i + 1:03d}"),
                        workflow_step=step.name,
                        assigned_role=agent_role,
                        description=t.get("description", t.get("title", "")),
                        required_inputs=step.inputs,
                        expected_outputs=step.outputs,
                        acceptance_criteria=t.get("acceptance_criteria", []),
                        dependencies=t.get("dependencies", []),
                        stitch_screens=stitch_screens,
                        estimated_complexity=complexity,
                    ))
                if result:
                    return result

        return [WorkflowTaskState(
            task_id=f"STEP-{existing_count + 1:03d}",
            workflow_step=step.name,
            assigned_role=step.agent_role,
            description=f"Execute step: {step.name}",
            required_inputs=step.inputs,
            expected_outputs=step.outputs,
        )]

    def _recover_or_create_tasks(self, step: WorkflowStepDefinition) -> list[WorkflowTaskState]:
        """Recover persisted tasks for a step (resume) or create new ones.

        On resume, state.workflow_tasks may already contain tasks from a prior
        run that was interrupted mid-step. If we find tasks for this step, we
        reuse them (preserving their COMPLETED/FAILED statuses) so that
        _execute_step_tasks can skip already-completed work.

        Before resetting a failed/in-progress task to PENDING, we check whether
        the agent already wrote its expected output artifacts to disk. If all
        outputs exist and pass schema validation, the task is promoted to
        COMPLETED — avoiding expensive re-execution of work already done.

        If no prior tasks exist for this step, we create fresh ones and append
        them to the state.
        """
        existing = [t for t in self.state.workflow_tasks if t.workflow_step == step.name]
        if existing:
            promoted = 0
            reset = 0
            for t in existing:
                if t.status in (TaskStatus.FAILED, TaskStatus.IN_PROGRESS, TaskStatus.BLOCKED):
                    if self._task_outputs_already_exist(t, step):
                        t.status = TaskStatus.COMPLETED
                        t.error = None
                        promoted += 1
                        logger.info(
                            f"Task {t.task_id} promoted to COMPLETED — "
                            f"output artifacts already exist on disk"
                        )
                    else:
                        t.status = TaskStatus.PENDING
                        t.error = None
                        reset += 1
                    # Do NOT reset t.retry_count — preserve history from prior run

            completed = sum(1 for t in existing if t.status == TaskStatus.COMPLETED)
            pending = sum(1 for t in existing if t.status == TaskStatus.PENDING)
            logger.info(
                f"Recovered {len(existing)} task(s) for step '{step.name}' from prior run "
                f"({completed} completed [{promoted} promoted], "
                f"{pending} pending [{reset} reset])"
            )
            return existing

        tasks = self._create_tasks_for_step(step)
        self.state.workflow_tasks.extend(tasks)
        return tasks

    def _task_outputs_already_exist(
        self, task: WorkflowTaskState, step: WorkflowStepDefinition,
    ) -> bool:
        """Check whether a task's expected output artifacts already exist and are valid.

        For implementation tasks (code changes), this always returns False since
        we can't easily verify partial code work. For artifact-producing tasks
        (PRD, Architecture, etc.), we check if the step's output artifacts exist
        on disk and pass schema validation.
        """
        workspace = Path(self.state.workspace_dir)

        # Implementation roles write code, not artifacts — can't verify completion
        if task.assigned_role in _IMPLEMENTATION_ROLES:
            # But check if this is the ONLY task in the step and the step's
            # output artifacts exist (e.g., a single engineer writing tests
            # that also produces an artifact)
            if not step.outputs:
                return False

        # Check step-level output artifacts
        artifacts_to_check = step.outputs if step.outputs else []
        if not artifacts_to_check:
            return False

        for artifact_name in artifacts_to_check:
            artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
            if not artifact_path.exists():
                return False
            validation = validate_artifact_file(artifact_path, artifact_name)
            if not validation.valid:
                return False

        return True

    def _build_task_prompt(
        self,
        step: WorkflowStepDefinition,
        task: WorkflowTaskState,
        workspace: Path,
    ) -> str:
        """Build the prompt for executing a task within a step."""
        from orchestrator.phases import (
            PROMPT_BUILDERS,
            _inject_knowledge_context,
            _inject_spawn_instructions,
            _exploration_instruction,
            _inject_cumulative_context,
            _inject_artifact_digests,
        )

        builder = PROMPT_BUILDERS.get(task.assigned_role)
        if not builder:
            builder = PROMPT_BUILDERS.get(step.agent_role)

        if builder:
            task_data = None
            if step.name == "Implementation" and task.description:
                task_data = {
                    "task_id": task.task_id,
                    "description": task.description,
                    "acceptance_criteria": task.acceptance_criteria,
                    "dependencies": task.dependencies,
                }
                if task.stitch_screens:
                    task_data["stitch_screens"] = [
                        {"name": s.name, "screen_id": s.screen_id}
                        for s in task.stitch_screens
                    ]
            return builder(
                feature_request=self.state.feature_request,
                workspace=workspace,
                config=self.config,
                task_data=task_data,
            )

        role_def = get_role(task.assigned_role)
        artifacts_dir = workspace / "artifacts"

        knowledge_section = _inject_knowledge_context(self.config)
        cumulative_section = _inject_cumulative_context(workspace)
        # Pass artifact cache to avoid per-task disk reads (bottleneck 003 optimization)
        artifact_digest_section = _inject_artifact_digests(
            workspace, list(step.inputs), self.config,
            artifact_cache=self._artifact_cache,
        )
        exploration = _exploration_instruction(self.config, role=task.assigned_role.value)

        input_section = ""
        if step.inputs:
            input_files = "\n".join(f"- {artifacts_dir}/{name}.json" for name in step.inputs)
            input_section = f"\n## Input Artifacts\n\n{input_files}\n"

        output_section = ""
        if step.outputs:
            output_lines = []
            for name in step.outputs:
                output_lines.append(f"  **{artifacts_dir}/{name}.json**")
            output_list = "\n".join(output_lines)
            output_section = (
                f"\n## REQUIRED Output Artifacts\n\n"
                f"You MUST create these files using the **Write tool**:\n\n"
                f"{output_list}\n\n"
                f"**CRITICAL**: Use the Write tool to physically create each file on disk.\n"
                f"Do NOT just output JSON in your response text — downstream phases depend on "
                f"the file existing at the exact path above.\n"
                f"After writing each file, use the Read tool to verify it was created successfully.\n"
            )

        access_note = ""
        if role_def.access.value == "read_only":
            access_note = "\n\nIMPORTANT: Do NOT modify any code files. You are read-only."

        spawn_section = _inject_spawn_instructions(self.config, task.assigned_role.value)

        # Inject partial output from prior crash attempt if available
        prior_context = ""
        partial_path = artifacts_dir / ".partial" / f"{task.task_id}_output.txt"
        if partial_path.exists():
            try:
                prior_output = partial_path.read_text()
                prior_context = f"""## Prior Attempt Context

A previous attempt on this task was interrupted. Here is the partial output from that attempt (use it as context; do not repeat completed work):

```
{prior_output}
```

"""
            except OSError:
                pass

        return f"""You are the {role_def.title} for this project.

{knowledge_section}## Task

{self.state.feature_request}

## Step: {step.name}

{task.description}

## Your Role

{role_def.responsibility}
{input_section}{output_section}{cumulative_section}{artifact_digest_section}{prior_context}
## Instructions

1. Read all input artifacts listed above
2. {exploration}
3. Perform your role's responsibilities
4. For EACH output artifact listed above: call the **Write tool** with the exact file path and valid JSON content. Then call **Read** to verify the file exists.{access_note}
{spawn_section}"""

    # ------------------------------------------------------------------
    # Verdict gate — checks artifact verdicts and runs targeted rework
    # ------------------------------------------------------------------

    # Artifacts whose verdict field must pass for the step to advance.
    _VERDICT_ARTIFACTS: dict[str, str] = {
        "review": "verdict",
        "qa_report": "verdict",
        "qa_browser_report": "verdict",
        "env_setup_report": "verdict",
        "build_verification_report": "verdict",
        "threat_model": "verdict",
        "vulnerability_report": "verdict",
        "fixer_report": "verdict",
    }

    # Verdict values that indicate the step must NOT advance.
    _FAILING_VERDICTS: dict[str, frozenset[str]] = {
        "review": frozenset({ReviewVerdict.REJECT.value, ReviewVerdict.REQUEST_CHANGES.value}),
        "qa_report": frozenset({QAVerdict.FAIL.value}),
        "qa_browser_report": frozenset({QAVerdict.FAIL.value}),
        "env_setup_report": frozenset({QAVerdict.FAIL.value}),
        "build_verification_report": frozenset({QAVerdict.FAIL.value}),
        "threat_model": frozenset({SecurityVerdict.FAIL.value}),
        "vulnerability_report": frozenset({SecurityVerdict.FAIL.value}),
        "fixer_report": frozenset({"escalate"}),
    }

    # Severities that block the pipeline — anything below this (minor, nit) is accepted.
    _BLOCKING_SEVERITIES: frozenset[str] = frozenset({"critical", "major"})

    def _check_verdict_gate(self, step: WorkflowStepDefinition, workspace: Path) -> str | None:
        """Check whether verdict-bearing artifacts contain a passing verdict.

        Returns ``None`` when the step may advance (no verdict artifacts, or
        all verdicts pass).  Returns an error description string when a
        negative verdict is found.

        For **review** artifacts, even if the verdict is ``reject`` or
        ``request_changes``, the step still advances when none of the
        listed issues are ``critical`` or ``major``.  This avoids
        expensive rework cycles for cosmetic / minor feedback.
        """
        artifact_dir = workspace / "artifacts"

        for artifact_name in step.outputs:
            if artifact_name not in self._VERDICT_ARTIFACTS:
                continue

            artifact_path = artifact_dir / f"{artifact_name}.json"
            if not artifact_path.exists():
                continue

            try:
                data = json.loads(artifact_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Could not read %s for verdict check: %s", artifact_path, exc)
                continue

            field = self._VERDICT_ARTIFACTS[artifact_name]
            raw_verdict = data.get(field)
            if raw_verdict is None:
                continue

            # Normalize AICoder-style verdicts (pass→approve, fail→reject)
            if artifact_name == "review":
                raw_verdict = normalize_verdict(raw_verdict)

            failing = self._FAILING_VERDICTS.get(artifact_name, frozenset())
            if raw_verdict in failing:
                issues = data.get("issues", [])
                issue_count = len(issues) if isinstance(issues, list) else 0

                # --- Severity-aware pass for review artifacts ---
                # If the review verdict is negative but every listed issue
                # is minor/nit (no critical or major), accept and advance.
                # When the issues list is empty, trust the verdict — the
                # reviewer may have high-level concerns not captured as
                # structured issues.
                if artifact_name == "review" and isinstance(issues, list) and issues:
                    has_blocking = any(
                        issue.get("severity", "").lower() in self._BLOCKING_SEVERITIES
                        for issue in issues
                        if isinstance(issue, dict)
                    )
                    if not has_blocking:
                        logger.info(
                            "Review verdict is '%s' but no critical/major issues found "
                            "(%d minor/nit) — accepting and advancing.",
                            raw_verdict, issue_count,
                        )
                        return None

                summary = data.get("summary", "")[:200]
                return (
                    f"{artifact_name} verdict: {raw_verdict}"
                    + (f" ({issue_count} issue(s))" if issue_count else "")
                    + (f" — {summary}" if summary else "")
                )

        return None

    def _archive_verdict_artifact(
        self,
        artifact_name: str,
        workspace: Path,
        cycle: int,
    ) -> Path | None:
        """Rename a verdict artifact to preserve the rejected version.

        Returns the archive path, or ``None`` if the artifact was not found.
        """
        artifact_path = workspace / "artifacts" / f"{artifact_name}.json"
        if not artifact_path.exists():
            return None
        archive_path = workspace / "artifacts" / f"{artifact_name}-cycle-{cycle}.json"
        artifact_path.rename(archive_path)
        logger.info("Archived rejected artifact: %s → %s", artifact_path.name, archive_path.name)
        return archive_path

    def _build_fix_prompt(
        self,
        step: WorkflowStepDefinition,
        workspace: Path,
        feedback_data: dict[str, Any],
        artifact_name: str,
        cycle: int,
    ) -> str:
        """Build a targeted fix prompt from review/QA feedback.

        The prompt instructs the engineer to apply ONLY the changes required
        to address the specific issues — not to re-implement from scratch.
        """
        from orchestrator.phases import (
            _inject_knowledge_context,
            _inject_cumulative_context,
        )

        knowledge_section = _inject_knowledge_context(self.config)
        cumulative_section = _inject_cumulative_context(workspace)

        issues = feedback_data.get("issues", [])
        summary = feedback_data.get("summary", "No summary provided.")
        verdict = feedback_data.get("verdict", "unknown")

        issues_text = ""
        if issues:
            issue_lines = []
            for i, issue in enumerate(issues, 1):
                severity = issue.get("severity", "unknown")
                desc = issue.get("description", "")
                file_ref = issue.get("file", "")
                line_ref = issue.get("line", "")
                suggestion = issue.get("suggestion", "")
                loc = f" ({file_ref}:{line_ref})" if file_ref else ""
                sug = f"\n   Suggestion: {suggestion}" if suggestion else ""
                issue_lines.append(f"{i}. [{severity}]{loc} {desc}{sug}")
            issues_text = "\n".join(issue_lines)

        # For QA reports, include test failure details
        test_results = feedback_data.get("test_results", {})
        test_section = ""
        if test_results:
            passed = test_results.get("passed", 0)
            failed = test_results.get("failed", 0)
            skipped = test_results.get("skipped", 0)
            test_section = f"\n\n## Test Results\n\nPassed: {passed} | Failed: {failed} | Skipped: {skipped}"

        return f"""{knowledge_section}## Targeted Fix — Rework Cycle {cycle + 1}

**IMPORTANT**: Do NOT re-implement the feature from scratch. Apply ONLY the
minimum targeted fixes to address the specific issues listed below. Keep all
existing working code intact.

## Feature Request

{self.state.feature_request}

## {artifact_name.replace('_', ' ').title()} Feedback (verdict: {verdict})

**Summary**: {summary}
{test_section}
## Issues to Fix

{issues_text if issues_text else "See summary above for details."}

{cumulative_section}
## Instructions

1. Read each issue carefully
2. Locate the affected file(s) and line(s)
3. Apply the minimum change required to resolve each issue
4. Do NOT refactor, restructure, or add features beyond what the issues require
5. Do NOT delete or rewrite files unless an issue explicitly requires it
6. After fixing, verify the changes compile and pass basic checks
"""

    async def _handle_verdict_rework(self, step: WorkflowStepDefinition) -> bool:
        """Handle a rejected verdict by running targeted fix → re-review cycles.

        Returns ``True`` if the verdict eventually passes, ``False`` if all
        rework cycles are exhausted (the pipeline should stop).
        """
        workspace = Path(self.state.workspace_dir)
        phase_key = self._step_to_phase_key(step)
        max_cycles = self.config.max_review_cycles

        for cycle in range(max_cycles):
            logger.info(
                "Verdict rework cycle %d/%d for step '%s'",
                cycle + 1, max_cycles, step.name,
            )
            print(
                f"\n\033[1;33m{'─'*60}\033[0m\n"
                f"\033[1;33m  REWORK CYCLE {cycle + 1}/{max_cycles}\033[0m  "
                f"\033[1m{step.name}\033[0m — verdict rejected, applying targeted fixes\n"
                f"\033[1;33m{'─'*60}\033[0m",
                flush=True,
            )

            # 1. Read feedback from the rejected artifact before archiving
            feedback_data: dict[str, Any] = {}
            rejected_artifact: str | None = None
            artifact_dir = workspace / "artifacts"
            for artifact_name in step.outputs:
                if artifact_name not in self._VERDICT_ARTIFACTS:
                    continue
                artifact_path = artifact_dir / f"{artifact_name}.json"
                if artifact_path.exists():
                    try:
                        data = json.loads(artifact_path.read_text(encoding="utf-8"))
                        raw_verdict = data.get("verdict", "")
                        if artifact_name == "review":
                            raw_verdict = normalize_verdict(raw_verdict)
                        failing = self._FAILING_VERDICTS.get(artifact_name, frozenset())
                        if raw_verdict in failing:
                            feedback_data = data
                            rejected_artifact = artifact_name
                            break
                    except (json.JSONDecodeError, OSError):
                        pass

            if not rejected_artifact:
                logger.warning("No rejected artifact found for rework — treating as pass")
                return True

            # 2. Archive the rejected artifact
            self._archive_verdict_artifact(rejected_artifact, workspace, cycle)

            # 3. Cluster issues and decide between parallel vs single-agent path
            from types import SimpleNamespace
            raw_issues = feedback_data.get("issues", [])
            adapted_issues: list[Any] = []
            for _i in raw_issues:
                if isinstance(_i, dict):
                    adapted_issues.append(SimpleNamespace(
                        file_path=_i.get("file") or _i.get("file_path"),
                    ))
                else:
                    _fp = getattr(_i, "file_path", None) or getattr(_i, "file", None)
                    adapted_issues.append(SimpleNamespace(file_path=_fp))
            clusters = cluster_issues(adapted_issues)

            use_parallel = (
                len(clusters) >= 2
                and self.config.fixer.parallel_fixers
                and not self.dry_run
            )

            if use_parallel:
                # --- Parallel fixer dispatch path ---
                from orchestrator.phases import build_parallel_fixer_prompt

                logger.info(
                    "Parallel fixer dispatch: %d clusters detected for step '%s' cycle %d",
                    len(clusters), step.name, cycle + 1,
                )

                if self.run_logger:
                    self.run_logger.log_event("verdict_rework_fix_parallel", {
                        "step": step.name,
                        "artifact": rejected_artifact,
                        "cycle": cycle + 1,
                        "max_cycles": max_cycles,
                        "clusters": len(clusters),
                        "issue_count": len(raw_issues),
                    })

                dispatch_result = await dispatch_parallel_fixers(
                    clusters,
                    config=self.config.fixer,
                    project_root=self.project_root,
                    workspace=workspace,
                    state=self.state,
                    prompt_builder=lambda c: build_parallel_fixer_prompt(
                        c, self.state.feature_request, workspace,
                    ),
                    run_logger=self.run_logger,
                )

                # Record telemetry
                self.state.parallel_fixer_rounds.append(
                    ParallelFixerRoundRecord(
                        cycle_index=cycle,
                        clusters_detected=len(clusters),
                        agents_spawned=dispatch_result.clusters_dispatched,
                        agents_succeeded=len(dispatch_result.agents_succeeded),
                        agents_failed=len(dispatch_result.agents_failed),
                        total_cost_usd=dispatch_result.total_cost_usd,
                    )
                )

                # Update total cost
                self.state.total_cost_usd += dispatch_result.total_cost_usd

            else:
                # --- Single-agent fix path (original behaviour) ---
                fix_prompt = self._build_fix_prompt(
                    step, workspace, feedback_data, rejected_artifact, cycle,
                )

                # Use the same agent role that owns this step
                fix_agent_role = step.agent_role
                agent_name = role_to_legacy_agent_name(fix_agent_role)
                agent_config = self.config.agents.get(agent_name)
                model = agent_config.model if agent_config else ModelTier.SONNET
                max_turns = agent_config.max_turns if agent_config else 40

                invocation = AgentInvocation(
                    agent_name=agent_name,
                    display_name=f"{agent_name}-fix-cycle-{cycle}",
                    prompt=fix_prompt,
                    model=model,
                    max_turns=max_turns,
                    workspace_dir=str(workspace),
                    project_root=str(self.project_root),
                    mcp_servers=self._mcp_servers_for_role(fix_agent_role.value),
                )

                if self.run_logger:
                    self.run_logger.log_event("verdict_rework_fix", {
                        "step": step.name,
                        "artifact": rejected_artifact,
                        "cycle": cycle + 1,
                        "max_cycles": max_cycles,
                        "issue_count": len(raw_issues),
                    })

                fix_result = await invoke_agent(invocation, run_state=self.state)
                self.state.total_cost_usd += fix_result.cost_usd

                if not fix_result.success:
                    logger.error("Fix agent failed during rework cycle %d — escalating", cycle + 1)
                    self.state.phases[phase_key].status = PhaseStatus.FAILED
                    self.state.phases[phase_key].error = (
                        f"Fix agent failed during rework cycle {cycle + 1}"
                    )
                    return False

            # 4. Re-evaluate: targeted re-evaluation focused on the fixed issues only.
            # We deliberately bypass the full _execute_step here to avoid running the
            # entire test suite / all acceptance criteria again from scratch, which can
            # exhaust agent turns before the report is written.
            if step.name in self.state.completed_steps:
                self.state.completed_steps.remove(step.name)
            self.state.phases[phase_key] = PhaseState(status=PhaseStatus.RUNNING)
            self.state.workflow_tasks = [
                t for t in self.state.workflow_tasks if t.workflow_step != step.name
            ]

            result = await self._invoke_verdict_reeval(
                step, workspace, feedback_data, rejected_artifact, cycle,
            )

            if result == "completed":
                # 5. Re-verify: read the artifact from disk and confirm verdict is passing
                residual = self._check_verdict_gate(step, workspace)
                if residual:
                    logger.warning(
                        "Step '%s' returned completed but verdict still failing on disk: %s",
                        step.name, residual,
                    )
                    # Treat as verdict_rejected — try another cycle
                    if step.name in self.state.completed_steps:
                        self.state.completed_steps.remove(step.name)
                    continue

                logger.info(
                    "Verdict VERIFIED passing after rework cycle %d for step '%s'",
                    cycle + 1, step.name,
                )
                return True
            elif result == "verdict_rejected":
                logger.info(
                    "Verdict still negative after rework cycle %d for step '%s'",
                    cycle + 1, step.name,
                )
                continue  # Try another rework cycle
            else:
                # Hard failure (e.g. agent crash, missing artifacts)
                logger.error(
                    "Step '%s' hard-failed during rework re-execution (result=%s)",
                    step.name, result,
                )
                return False

        # All rework cycles exhausted
        logger.error(
            "Max verdict rework cycles (%d) exhausted for step '%s' — escalating to human",
            max_cycles, step.name,
        )
        self.state.phases[phase_key].status = PhaseStatus.FAILED
        self.state.phases[phase_key].error = (
            f"Verdict still rejected after {max_cycles} rework cycle(s)"
        )
        self._emit_phase_complete(step, success=False, artifact_valid=True)
        return False

    async def _invoke_verdict_reeval(
        self,
        step: WorkflowStepDefinition,
        workspace: Path,
        prior_feedback: dict[str, Any],
        artifact_name: str,
        cycle: int,
    ) -> str:
        """Invoke the verdict step's agent with a focused re-evaluation prompt.

        Rather than re-running the full evaluation from scratch (which risks
        exhausting agent turns before the artifact is written), this injects
        the prior issues as context and asks the agent to re-verify only those
        specific items plus any new regressions.

        Returns ``"completed"``, ``"verdict_rejected"``, or ``"failed"``.
        """
        phase_key = self._step_to_phase_key(step)
        artifacts_dir = workspace / "artifacts"

        # Build a focused prompt that includes the prior issues as context
        prior_issues: list[dict[str, Any]] = prior_feedback.get("issues", [])
        prior_summary: str = prior_feedback.get("summary", "")

        issue_lines: list[str] = []
        for i, issue in enumerate(prior_issues, 1):
            sev = issue.get("severity", "?")
            file_ref = issue.get("file", "")
            line_ref = issue.get("line", "")
            desc = issue.get("description", "")
            loc = f" `{file_ref}:{line_ref}`" if file_ref else ""
            issue_lines.append(f"{i}. **[{sev}]**{loc} {desc}")
        issues_text = "\n".join(issue_lines) if issue_lines else "(none listed)"

        # Get the base prompt from the registered builder for this role
        from orchestrator.phases import PROMPT_BUILDERS
        builder = PROMPT_BUILDERS.get(step.agent_role)
        if builder:
            base_prompt = builder(
                feature_request=self.state.feature_request,
                workspace=workspace,
                config=self.config,
            )
        else:
            base_prompt = (
                f"Re-evaluate the implementation for step: {step.name}.\n"
                f"Write output to {artifacts_dir}/{artifact_name}.json"
            )

        rework_prefix = f"""## REWORK RE-EVALUATION (Cycle {cycle + 1})

The fix agent has attempted to resolve the issues found in the previous evaluation.
Your job is **targeted re-verification**, not a full re-evaluation from scratch.

**Previous evaluation summary:** {prior_summary}

**Issues to re-verify (were these fixed?):**
{issues_text}

### Instructions for this re-evaluation

1. Re-check **each issue above** — confirm fixed or still present
2. Run only the **directly relevant tests** (not the entire suite unless fast)
3. Scan the diff/changed files for any **new regressions** introduced by the fix
4. Write your complete `{artifact_name}.json` — even if issues remain, the file MUST be written

Do NOT re-check acceptance criteria that were already passing — focus only on the items above.

---

"""
        prompt = rework_prefix + base_prompt

        # Invoke the step's own agent with the focused prompt
        agent_name = role_to_legacy_agent_name(step.agent_role)
        agent_config = self.config.agents.get(agent_name)
        model = agent_config.model if agent_config else ModelTier.SONNET
        # Give extra turns to ensure the report is written
        base_turns = agent_config.max_turns if agent_config else 40
        max_turns = min(base_turns + 20, 200)

        invocation = AgentInvocation(
            agent_name=agent_name,
            display_name=f"{agent_name}-reeval-cycle-{cycle}",
            prompt=prompt,
            model=model,
            max_turns=max_turns,
            workspace_dir=str(workspace),
            project_root=str(self.project_root),
            mcp_servers=self._mcp_servers_for_role(step.agent_role.value),
        )

        if self.run_logger:
            self.run_logger.log_event("verdict_rework_reeval", {
                "step": step.name,
                "artifact": artifact_name,
                "cycle": cycle + 1,
                "prior_issue_count": len(prior_issues),
                "max_turns": max_turns,
            })

        reeval_result = await invoke_agent(invocation, run_state=self.state)
        self.state.total_cost_usd += reeval_result.cost_usd

        if not reeval_result.success:
            logger.error(
                "Re-evaluation agent failed for step '%s' cycle %d", step.name, cycle + 1,
            )
            self.state.phases[phase_key].status = PhaseStatus.FAILED
            self.state.phases[phase_key].error = (
                f"Re-evaluation agent failed during rework cycle {cycle + 1}"
            )
            return "failed"

        # Capture agent output for artifact rescue (guard against non-string output in tests)
        self._task_outputs[f"reeval-{cycle}"] = reeval_result.output if isinstance(reeval_result.output, str) else ""

        # --- Artifact rescue: try to extract the artifact if agent didn't write it ---
        artifact_path = artifacts_dir / f"{artifact_name}.json"
        if not artifact_path.exists():
            # Layer 1: misplaced file rescue
            self._rescue_misplaced_artifacts([artifact_name], workspace)

        if not artifact_path.exists():
            # Layer 2: extract from agent output text
            extracted = self._rescue_artifacts_from_output([artifact_name], workspace)
            if extracted:
                logger.info(
                    "Re-evaluation: rescued '%s' from agent output text", artifact_name,
                )

        if not artifact_path.exists():
            logger.error(
                "Re-evaluation: '%s.json' not written after cycle %d — "
                "artifact rescue also failed",
                artifact_name, cycle + 1,
            )
            self.state.phases[phase_key].status = PhaseStatus.FAILED
            self.state.phases[phase_key].error = (
                f"Re-evaluation did not produce {artifact_name}.json in rework cycle {cycle + 1}"
            )
            return "failed"

        # --- Verdict check ---
        verdict_failure = self._check_verdict_gate(step, workspace)
        if verdict_failure:
            self.state.phases[phase_key].error = verdict_failure
            return "verdict_rejected"

        self.state.phases[phase_key].status = PhaseStatus.COMPLETED
        self.state.completed_steps.append(step.name)
        self._emit_phase_complete(step, success=True, artifact_valid=True)
        return "completed"

    async def _handle_step_failure(self, step: WorkflowStepDefinition, *, _routing_depth: int = 0) -> bool:
        """Handle a failed step according to on_fail routing."""
        if _routing_depth >= 3:
            logger.error(f"Max on_fail routing depth (3) reached for step '{step.name}' — stopping")
            return False

        phase_key = self._step_to_phase_key(step)
        phase_state = self.state.phases[phase_key]

        if step.on_fail == "escalate":
            logger.error(f"Step '{step.name}' failed — escalating to human")
            return False

        target_step_name = step.on_fail
        target_step = next((s for s in self.workflow.steps if s.name == target_step_name), None)
        if target_step is None:
            logger.error(f"on_fail target '{target_step_name}' not found — escalating")
            return False

        if phase_state.retry_count >= step.max_retries:
            logger.error(f"Max retries ({step.max_retries}) exhausted for '{step.name}' — escalating")
            return False

        phase_state.retry_count += 1
        logger.info(f"Routing back to step '{target_step_name}' (retry {phase_state.retry_count}/{step.max_retries})")

        if target_step_name in self.state.completed_steps:
            self.state.completed_steps.remove(target_step_name)

        target_idx = next(i for i, s in enumerate(self.workflow.steps) if s.name == target_step_name)
        current_idx = next(i for i, s in enumerate(self.workflow.steps) if s.name == step.name)

        for retry_step in self.workflow.steps[target_idx:current_idx + 1]:
            if retry_step.name in self.state.completed_steps:
                self.state.completed_steps.remove(retry_step.name)
            result = await self._execute_step(retry_step)
            if result != "completed":
                return False

        return True

    async def _wait_for_approval(self, step: WorkflowStepDefinition) -> bool:
        """Wait for human approval at a gate."""
        logger.info(f"\n{'='*60}")
        logger.info(f"APPROVAL GATE: {step.name}")
        logger.info(f"The workflow requires human approval before proceeding.")
        logger.info(f"{'='*60}")

        self.progress.show("approval_gate")

        if self.approval_callback:
            return await self.approval_callback(step)

        # File-based IPC: write a prompt file so the mobile API / Flutter app
        # can surface the approval request and respond without blocking the
        # event loop.  Falls back to terminal input only when running attached
        # to a real TTY (CLI usage).
        run_id = self.state.run_id
        workspace = Path(self.state.workspace_dir)
        try:
            from orchestrator.prompt_manager import cleanup_prompt_files, write_prompt

            prompt_id = write_prompt(
                run_id=run_id,
                workspace=workspace,
                question=f"Approve step '{step.name}'?",
                prompt_type="single_choice",
                options=["Approve", "Reject"],
            )
            response_file = workspace / f".response-{run_id}.json"
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 600  # 10-minute timeout
            while loop.time() < deadline:
                if response_file.exists():
                    try:
                        data = json.loads(response_file.read_text(encoding="utf-8"))
                        if data.get("prompt_id") == prompt_id:
                            answer = data.get("response", "").lower()
                            cleanup_prompt_files(run_id, workspace)
                            return answer in ("approve", "y", "yes")
                    except (json.JSONDecodeError, OSError):
                        pass
                await asyncio.sleep(2.0)

            cleanup_prompt_files(run_id, workspace)
            logger.warning("Timeout waiting for approval of step '%s'", step.name)
            return False
        except Exception:
            pass

        # Last resort: terminal input (only works when stdin is a TTY)
        try:
            from orchestrator.main import _ring_alarm
            _ring_alarm()
            response = input(f"\nApprove step '{step.name}'? [y/N]: ").strip().lower()
            return response in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False

    def _partition_by_file_conflicts(
        self,
        tasks: list[WorkflowTaskState],
    ) -> tuple[list[WorkflowTaskState], list[WorkflowTaskState]]:
        """Split tasks into non-conflicting (safe for parallel) and conflicting groups."""
        workspace = Path(self.state.workspace_dir)
        tasks_path = workspace / "artifacts" / "tasks.json"
        file_map: dict[str, list[str]] = {}

        if tasks_path.exists():
            with open(tasks_path) as f:
                data = json.load(f)
            for t in data.get("tasks", []):
                file_map[t.get("task_id", "")] = t.get("files_to_modify", [])

        seen_files: set[str] = set()
        no_conflict: list[WorkflowTaskState] = []
        conflict: list[WorkflowTaskState] = []

        for task in tasks:
            files = set(file_map.get(task.task_id, []))
            if files & seen_files:
                conflict.append(task)
            else:
                no_conflict.append(task)
                seen_files |= files

        return no_conflict, conflict

    def _step_to_phase_key(self, step: WorkflowStepDefinition) -> str:
        """Convert a step to a phase key for state tracking."""
        return step.name.lower().replace(" ", "_")


# ---------------------------------------------------------------------------
# DAG Scheduler — computes dependency waves for parallel execution
# ---------------------------------------------------------------------------

def _compute_dependency_waves(
    tasks: list[WorkflowTaskState],
) -> list[list[WorkflowTaskState]]:
    """Compute execution waves from a task dependency graph (topological sort).

    Tasks are grouped into waves where:
    - All tasks within a wave have no dependencies on each other
    - A wave only starts after all previous waves complete
    - Tasks with unresolvable dependencies are placed in the last wave

    Example:
        TASK-001: no deps          → Wave 1
        TASK-002: no deps          → Wave 1
        TASK-003: depends on 001   → Wave 2
        TASK-004: depends on 001   → Wave 2
        TASK-005: depends on 003,004 → Wave 3

        Result: 3 waves, spawning [2, 2, 1] agents respectively
    """
    if not tasks:
        return []

    task_map: dict[str, WorkflowTaskState] = {t.task_id: t for t in tasks}
    task_ids = set(task_map.keys())

    # Build adjacency: task_id -> set of task_ids it depends on (within this step)
    deps: dict[str, set[str]] = {}
    for task in tasks:
        # Only consider dependencies that are in this step's task set
        deps[task.task_id] = set(task.dependencies) & task_ids

    # Kahn's algorithm for topological sort into waves
    waves: list[list[WorkflowTaskState]] = []
    completed: set[str] = set()
    remaining = set(task_ids)

    while remaining:
        # Find tasks whose dependencies are all completed
        ready = [
            tid for tid in remaining
            if deps[tid].issubset(completed)
        ]

        if not ready:
            # Circular dependency or unresolvable — dump everything remaining
            logger.warning(
                f"Circular or unresolvable dependencies detected for: "
                f"{remaining}. Running them sequentially."
            )
            waves.append([task_map[tid] for tid in sorted(remaining)])
            break

        wave = [task_map[tid] for tid in ready]
        waves.append(wave)

        completed.update(ready)
        remaining -= set(ready)

    return waves
