"""FanOut utilities: parallel agent coordination, memory management, telemetry, and merge."""

from orchestrator.fanout.coordinator import (
    FanOutAgentSpec,
    FanOutCoordinator,
    FanOutDispatchResult,
)
from orchestrator.fanout.engineering_plan import run_engineering_plan_fanout
from orchestrator.fanout.memory_namespace import MemoryNamespaceManager
from orchestrator.fanout.merge import (
    MergeValidationError,
    merge_architecture_artifacts,
    merge_engineering_plan_artifacts,
    merge_task_breakdown_artifacts,
    merge_ux_artifacts,
    resolve_tech_decision_conflicts,
    validate_merged_artifact,
)
from orchestrator.fanout.task_breakdown import run_task_breakdown_fanout
from orchestrator.fanout.telemetry import FanOutTelemetry
from orchestrator.fanout.ux import run_ux_fanout

__all__ = [
    "FanOutAgentSpec",
    "FanOutCoordinator",
    "FanOutDispatchResult",
    "FanOutTelemetry",
    "MemoryNamespaceManager",
    "MergeValidationError",
    "merge_architecture_artifacts",
    "merge_engineering_plan_artifacts",
    "merge_task_breakdown_artifacts",
    "merge_ux_artifacts",
    "resolve_tech_decision_conflicts",
    "run_engineering_plan_fanout",
    "run_task_breakdown_fanout",
    "run_ux_fanout",
    "validate_merged_artifact",
]
