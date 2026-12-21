"""Integration tests for engine.py fan-out dispatch integration (TASK-017).

Verifies that:
1. Fan-out coordinators are called when conditions are met.
2. The single-agent path is used when fan-out returns None (turbo mode).
3. config.fanout_enabled=False disables all fan-out.
4. The existing single-agent code path is never modified.
5. Fan-out coordinator failure falls back to single-agent execution.
6. Phase artifact validation gates are applied to fan-out results.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestrator.engine import (
    OrchestratorEngine,
    _FANOUT_ARTIFACT_FILE,
    _FANOUT_ELIGIBLE_PHASES,
    _FANOUT_PHASE_MAP,
)
from orchestrator.models import (
    ModelTier,
    OrchestratorConfig,
    PhaseState,
    PhaseStatus,
    RunState,
    SpeedMode,
    WorkflowType,
)


# ===================================================================
# Helpers / fixtures
# ===================================================================


def _make_config(
    speed_mode: SpeedMode | None = SpeedMode.STANDARD,
    fanout_enabled: bool = True,
    **overrides: Any,
) -> OrchestratorConfig:
    """Create a minimal OrchestratorConfig for testing."""
    defaults: dict[str, Any] = {
        "workspace_dir": "/tmp/test_workspace",
        "speed_mode": speed_mode,
        "fanout_enabled": fanout_enabled,
        "auto_approve": True,
    }
    defaults.update(overrides)
    return OrchestratorConfig(**defaults)


def _make_state(phase_name: str = "architect") -> RunState:
    """Create a minimal RunState with the given phase initialized."""
    state = RunState(
        run_id="test-run-001",
        workflow_type=WorkflowType.FEATURE_DEVELOPMENT,
        feature_request="Build a test feature",
        workspace_dir="/tmp/test_workspace",
    )
    state.phases[phase_name] = PhaseState(model_tier=ModelTier.OPUS)
    return state


def _setup_workspace(tmp_path: Path) -> Path:
    """Create a workspace with artifacts directory and a dummy PRD."""
    workspace = tmp_path / "workspace"
    artifacts = workspace / "artifacts"
    artifacts.mkdir(parents=True)
    prd = {"title": "Test", "overview": "Test feature", "requirements": []}
    (artifacts / "prd.json").write_text(json.dumps(prd))
    return workspace


# ===================================================================
# Tests for _FANOUT_PHASE_MAP and _FANOUT_ELIGIBLE_PHASES constants
# ===================================================================


class TestFanoutConstants:
    """Verify the mapping and eligible phases constants."""

    def test_eligible_phases_are_four(self):
        assert _FANOUT_ELIGIBLE_PHASES == frozenset(
            {"architecture", "engineering_plan", "ux", "task_breakdown"}
        )

    def test_architect_maps_to_architecture(self):
        assert _FANOUT_PHASE_MAP["architect"] == "architecture"

    def test_architecture_maps_to_architecture(self):
        assert _FANOUT_PHASE_MAP["architecture"] == "architecture"

    def test_engineering_plan_maps_correctly(self):
        assert _FANOUT_PHASE_MAP["engineering_plan"] == "engineering_plan"

    def test_ux_maps_correctly(self):
        assert _FANOUT_PHASE_MAP["ux"] == "ux"

    def test_task_breakdown_maps_correctly(self):
        assert _FANOUT_PHASE_MAP["task_breakdown"] == "task_breakdown"

    def test_unmapped_phase_returns_none(self):
        assert _FANOUT_PHASE_MAP.get("qa") is None
        assert _FANOUT_PHASE_MAP.get("engineer") is None
        assert _FANOUT_PHASE_MAP.get("reviewer") is None


# ===================================================================
# Tests for config.fanout_enabled kill-switch
# ===================================================================


class TestFanoutEnabledConfig:
    """Verify the fanout_enabled config field."""

    def test_default_is_true(self):
        config = OrchestratorConfig(workspace_dir="/tmp/test")
        assert config.fanout_enabled is True

    def test_can_disable(self):
        config = OrchestratorConfig(workspace_dir="/tmp/test", fanout_enabled=False)
        assert config.fanout_enabled is False


# ===================================================================
# Tests for _try_fanout_phase
# ===================================================================


class TestTryFanoutPhase:
    """Test the _try_fanout_phase helper method on OrchestratorEngine."""

    @pytest.fixture
    def engine(self, tmp_path: Path):
        """Create an OrchestratorEngine with mocked internals."""
        config = _make_config()
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()
        eng.project_root = tmp_path
        return eng

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        return _setup_workspace(tmp_path)

    @pytest.mark.asyncio
    async def test_fanout_disabled_returns_none(self, tmp_path: Path, workspace: Path):
        """When fanout_enabled=False, _try_fanout_phase always returns None."""
        config = _make_config(fanout_enabled=False)
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()

        state = _make_state("architect")
        phase_def = MagicMock()

        result = await eng._try_fanout_phase(
            "architect", phase_def, state, workspace, "Build feature"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_turbo_mode_returns_none(self, tmp_path: Path, workspace: Path):
        """When speed_mode=TURBO, _try_fanout_phase returns None."""
        config = _make_config(speed_mode=SpeedMode.TURBO)
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()

        state = _make_state("architect")
        phase_def = MagicMock()

        result = await eng._try_fanout_phase(
            "architect", phase_def, state, workspace, "Build feature"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_unmapped_phase_returns_none(self, engine: OrchestratorEngine, workspace: Path):
        """Phases not in _FANOUT_PHASE_MAP return None."""
        state = _make_state("qa")
        phase_def = MagicMock()

        result = await engine._try_fanout_phase(
            "qa", phase_def, state, workspace, "Build feature"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_architecture_fanout_called(self, engine: OrchestratorEngine, workspace: Path):
        """When phase=architect, run_architecture_fanout is invoked."""
        state = _make_state("architect")
        phase_def = MagicMock()
        expected_artifact = {"components": [], "data_flow": [], "tech_decisions": []}

        with patch(
            "orchestrator.engine.run_architecture_fanout",
            new_callable=AsyncMock,
            return_value=expected_artifact,
        ) as mock_fanout:
            # Patch at import location in engine module
            with patch(
                "orchestrator.fanout.architecture.run_architecture_fanout",
                new_callable=AsyncMock,
                return_value=expected_artifact,
            ):
                result = await engine._try_fanout_phase(
                    "architect", phase_def, state, workspace, "Build feature"
                )

        assert result == expected_artifact

    @pytest.mark.asyncio
    async def test_architecture_fanout_none_falls_through(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When architecture fan-out returns None, method returns None."""
        state = _make_state("architect")
        phase_def = MagicMock()

        with patch(
            "orchestrator.fanout.architecture.run_architecture_fanout",
            new_callable=AsyncMock,
            return_value=None,
        ):
            result = await engine._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result is None

    @pytest.mark.asyncio
    async def test_engineering_plan_fanout_called(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When phase=engineering_plan, run_engineering_plan_fanout is invoked."""
        state = _make_state("engineering_plan")
        state.phases["engineering_plan"] = PhaseState(model_tier=ModelTier.SONNET)
        phase_def = MagicMock()
        expected_artifact = {"strategy": "test", "steps": []}

        mock_dispatch = MagicMock()
        mock_dispatch.artifact = expected_artifact

        with patch(
            "orchestrator.fanout.engineering_plan.run_engineering_plan_fanout",
            new_callable=AsyncMock,
            return_value=mock_dispatch,
        ):
            result = await engine._try_fanout_phase(
                "engineering_plan", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact

    @pytest.mark.asyncio
    async def test_ux_fanout_called(self, engine: OrchestratorEngine, workspace: Path):
        """When phase=ux, run_ux_fanout is invoked."""
        state = _make_state("ux")
        phase_def = MagicMock()
        expected_artifact = {"flows": [], "screens": []}

        with patch(
            "orchestrator.fanout.ux.run_ux_fanout",
            new_callable=AsyncMock,
            return_value=expected_artifact,
        ):
            result = await engine._try_fanout_phase(
                "ux", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact

    @pytest.mark.asyncio
    async def test_task_breakdown_fanout_called(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When phase=task_breakdown, run_task_breakdown_fanout is invoked."""
        state = _make_state("task_breakdown")
        state.phases["task_breakdown"] = PhaseState(model_tier=ModelTier.SONNET)
        phase_def = MagicMock()

        # Write tasks artifact
        tasks = {"tasks": [{"task_id": "T1", "description": "Do thing"}]}
        (workspace / "artifacts" / "tasks.json").write_text(json.dumps(tasks))

        expected_artifact = {"tasks": [{"task_id": "T1", "status": "refined"}]}
        mock_dispatch = MagicMock()
        mock_dispatch.artifact = expected_artifact

        with patch(
            "orchestrator.fanout.task_breakdown.run_task_breakdown_fanout",
            new_callable=AsyncMock,
            return_value=mock_dispatch,
        ):
            result = await engine._try_fanout_phase(
                "task_breakdown", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact

    @pytest.mark.asyncio
    async def test_fanout_exception_falls_back(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When a fan-out coordinator raises, we fall back to None (single-agent)."""
        state = _make_state("architect")
        phase_def = MagicMock()

        with patch(
            "orchestrator.fanout.architecture.run_architecture_fanout",
            new_callable=AsyncMock,
            side_effect=RuntimeError("coordinator crashed"),
        ):
            result = await engine._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result is None


# ===================================================================
# Tests for _run_phase fan-out integration
# ===================================================================


class TestRunPhaseFanoutIntegration:
    """Verify _run_phase integrates fan-out correctly."""

    @pytest.fixture
    def engine(self, tmp_path: Path):
        config = _make_config()
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()
        eng.project_root = tmp_path
        return eng

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        return _setup_workspace(tmp_path)

    @pytest.mark.asyncio
    async def test_fanout_success_skips_single_agent(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When fan-out succeeds, the single-agent _invoke_with_retry is NOT called."""
        state = _make_state("architect")
        expected_artifact = {"components": []}

        # Write the architecture artifact to disk (simulating what fan-out does)
        arch_artifact = workspace / "artifacts" / "architecture.json"
        arch_artifact.write_text(json.dumps(expected_artifact))

        with patch.object(
            engine,
            "_try_fanout_phase",
            new_callable=AsyncMock,
            return_value=expected_artifact,
        ) as mock_fanout, patch.object(
            engine,
            "_validate_phase_artifacts",
            return_value={},  # No errors
        ), patch.object(
            engine,
            "_invoke_with_retry",
            new_callable=AsyncMock,
        ) as mock_invoke:
            await engine._run_phase("architect", state, workspace, "Build feature")

        mock_fanout.assert_called_once()
        mock_invoke.assert_not_called()
        assert state.phases["architect"].status == PhaseStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_fanout_none_uses_single_agent(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When fan-out returns None, the single-agent path is used."""
        state = _make_state("architect")

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.cost_usd = 0.01
        mock_result.input_tokens = 100
        mock_result.output_tokens = 50
        mock_result.output = ""

        # Write architecture artifact to avoid validation failure
        (workspace / "artifacts" / "architecture.json").write_text(
            json.dumps({"components": []})
        )

        with patch.object(
            engine,
            "_try_fanout_phase",
            new_callable=AsyncMock,
            return_value=None,  # Fan-out not applicable
        ), patch.object(
            engine,
            "_invoke_with_retry",
            new_callable=AsyncMock,
            return_value=mock_result,
        ) as mock_invoke, patch.object(
            engine,
            "_validate_phase_artifacts",
            return_value={},
        ), patch.object(
            engine,
            "_run_spawn_loop_for_phase",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            await engine._run_phase("architect", state, workspace, "Build feature")

        mock_invoke.assert_called_once()

    @pytest.mark.asyncio
    async def test_fanout_validation_failure_marks_phase_failed(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When fan-out artifact fails validation, phase is marked FAILED."""
        state = _make_state("architect")

        with patch.object(
            engine,
            "_try_fanout_phase",
            new_callable=AsyncMock,
            return_value={"components": []},
        ), patch.object(
            engine,
            "_validate_phase_artifacts",
            return_value={"architecture": ["Missing required field: data_flow"]},
        ):
            await engine._run_phase("architect", state, workspace, "Build feature")

        assert state.phases["architect"].status == PhaseStatus.FAILED
        assert "Fan-out artifact validation" in state.phases["architect"].error

    @pytest.mark.asyncio
    async def test_non_fanout_phase_skips_fanout(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """Non-fanout phases (e.g. 'qa') should never trigger fan-out."""
        state = _make_state("qa")

        mock_result = MagicMock()
        mock_result.success = True
        mock_result.cost_usd = 0.01
        mock_result.input_tokens = 100
        mock_result.output_tokens = 50
        mock_result.output = ""

        (workspace / "artifacts" / "qa_report.json").write_text(json.dumps({"results": []}))

        with patch.object(
            engine,
            "_try_fanout_phase",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_fanout, patch.object(
            engine,
            "_invoke_with_retry",
            new_callable=AsyncMock,
            return_value=mock_result,
        ), patch.object(
            engine,
            "_validate_phase_artifacts",
            return_value={},
        ), patch.object(
            engine,
            "_run_spawn_loop_for_phase",
            new_callable=AsyncMock,
            return_value=mock_result,
        ):
            await engine._run_phase("qa", state, workspace, "Build feature")

        # _try_fanout_phase is called but returns None (qa not in map)
        mock_fanout.assert_called_once()


# ===================================================================
# Tests for speed-mode gating
# ===================================================================


class TestSpeedModeGating:
    """Verify speed-mode branching for fan-out dispatch."""

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        return _setup_workspace(tmp_path)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "speed_mode",
        [SpeedMode.STANDARD, SpeedMode.THOROUGH, SpeedMode.PARANOID],
    )
    async def test_non_turbo_modes_allow_fanout(
        self, workspace: Path, speed_mode: SpeedMode
    ):
        """Standard, thorough, and paranoid modes allow fan-out dispatch."""
        config = _make_config(speed_mode=speed_mode)
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()

        state = _make_state("architect")
        phase_def = MagicMock()
        expected = {"components": []}

        with patch(
            "orchestrator.fanout.architecture.run_architecture_fanout",
            new_callable=AsyncMock,
            return_value=expected,
        ):
            result = await eng._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result == expected

    @pytest.mark.asyncio
    async def test_turbo_mode_blocks_fanout(self, workspace: Path):
        """Turbo mode returns None for all fan-out eligible phases."""
        config = _make_config(speed_mode=SpeedMode.TURBO)
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()

        state = _make_state("architect")
        phase_def = MagicMock()

        result = await eng._try_fanout_phase(
            "architect", phase_def, state, workspace, "Build feature"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_none_speed_mode_defaults_to_standard(self, workspace: Path):
        """When speed_mode is None, defaults to STANDARD (fan-out enabled)."""
        config = _make_config(speed_mode=None)
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()

        state = _make_state("architect")
        phase_def = MagicMock()
        expected = {"components": []}

        with patch(
            "orchestrator.fanout.architecture.run_architecture_fanout",
            new_callable=AsyncMock,
            return_value=expected,
        ):
            result = await eng._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result == expected


# ===================================================================
# Tests for _FANOUT_ARTIFACT_FILE mapping
# ===================================================================


class TestFanoutArtifactFileMapping:
    """Verify the fan-out type → artifact filename mapping is complete."""

    def test_all_eligible_phases_have_artifact_file(self):
        """Every eligible fan-out phase type has an artifact file mapping."""
        for phase_type in _FANOUT_ELIGIBLE_PHASES:
            assert phase_type in _FANOUT_ARTIFACT_FILE, (
                f"Missing _FANOUT_ARTIFACT_FILE entry for '{phase_type}'"
            )

    def test_architecture_maps_to_architecture(self):
        assert _FANOUT_ARTIFACT_FILE["architecture"] == "architecture"

    def test_engineering_plan_maps_to_engineering_plan(self):
        assert _FANOUT_ARTIFACT_FILE["engineering_plan"] == "engineering_plan"

    def test_ux_maps_to_ux_spec(self):
        assert _FANOUT_ARTIFACT_FILE["ux"] == "ux_spec"

    def test_task_breakdown_maps_to_tasks(self):
        assert _FANOUT_ARTIFACT_FILE["task_breakdown"] == "tasks"


# ===================================================================
# Tests for artifact persistence after fan-out
# ===================================================================


class TestFanoutArtifactPersistence:
    """Verify that _try_fanout_phase writes merged artifacts to disk."""

    @pytest.fixture
    def engine(self, tmp_path: Path):
        config = _make_config()
        eng = OrchestratorEngine(config)
        eng.run_logger = MagicMock()
        eng.project_root = tmp_path
        return eng

    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        return _setup_workspace(tmp_path)

    @pytest.mark.asyncio
    async def test_architecture_artifact_written_to_disk(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """Architecture fan-out writes architecture.json to workspace/artifacts."""
        state = _make_state("architect")
        phase_def = MagicMock()
        expected_artifact = {"components": [{"name": "TestComponent"}], "data_flow": []}

        with patch(
            "orchestrator.engine.run_architecture_fanout",
            new_callable=AsyncMock,
            return_value=expected_artifact,
        ):
            result = await engine._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact
        artifact_path = workspace / "artifacts" / "architecture.json"
        assert artifact_path.exists(), "architecture.json was not written to disk"
        on_disk = json.loads(artifact_path.read_text())
        assert on_disk == expected_artifact

    @pytest.mark.asyncio
    async def test_engineering_plan_artifact_written_to_disk(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """Engineering plan fan-out writes engineering_plan.json to workspace/artifacts."""
        state = _make_state("engineering_plan")
        state.phases["engineering_plan"] = PhaseState(model_tier=ModelTier.SONNET)
        phase_def = MagicMock()
        expected_artifact = {"strategy": "test", "steps": [{"phase": "Phase 0"}]}

        mock_dispatch = MagicMock()
        mock_dispatch.artifact = expected_artifact

        with patch(
            "orchestrator.fanout.engineering_plan.run_engineering_plan_fanout",
            new_callable=AsyncMock,
            return_value=mock_dispatch,
        ):
            result = await engine._try_fanout_phase(
                "engineering_plan", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact
        artifact_path = workspace / "artifacts" / "engineering_plan.json"
        assert artifact_path.exists(), "engineering_plan.json was not written to disk"
        on_disk = json.loads(artifact_path.read_text())
        assert on_disk == expected_artifact

    @pytest.mark.asyncio
    async def test_ux_artifact_written_to_disk(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """UX fan-out writes ux_spec.json to workspace/artifacts."""
        state = _make_state("ux")
        phase_def = MagicMock()
        expected_artifact = {"flows": [{"name": "Login"}], "screens": []}

        with patch(
            "orchestrator.fanout.ux.run_ux_fanout",
            new_callable=AsyncMock,
            return_value=expected_artifact,
        ):
            result = await engine._try_fanout_phase(
                "ux", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact
        artifact_path = workspace / "artifacts" / "ux_spec.json"
        assert artifact_path.exists(), "ux_spec.json was not written to disk"
        on_disk = json.loads(artifact_path.read_text())
        assert on_disk == expected_artifact

    @pytest.mark.asyncio
    async def test_task_breakdown_artifact_written_to_disk(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """Task breakdown fan-out writes tasks.json to workspace/artifacts."""
        state = _make_state("task_breakdown")
        state.phases["task_breakdown"] = PhaseState(model_tier=ModelTier.SONNET)
        phase_def = MagicMock()

        tasks = {"tasks": [{"task_id": "T1", "description": "Do thing"}]}
        (workspace / "artifacts" / "tasks.json").write_text(json.dumps(tasks))

        expected_artifact = {"tasks": [{"task_id": "T1", "status": "refined"}]}
        mock_dispatch = MagicMock()
        mock_dispatch.artifact = expected_artifact

        with patch(
            "orchestrator.fanout.task_breakdown.run_task_breakdown_fanout",
            new_callable=AsyncMock,
            return_value=mock_dispatch,
        ):
            result = await engine._try_fanout_phase(
                "task_breakdown", phase_def, state, workspace, "Build feature"
            )

        assert result == expected_artifact
        artifact_path = workspace / "artifacts" / "tasks.json"
        assert artifact_path.exists(), "tasks.json was not written to disk"
        on_disk = json.loads(artifact_path.read_text())
        assert on_disk == expected_artifact

    @pytest.mark.asyncio
    async def test_none_result_does_not_write_artifact(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When fan-out returns None (e.g. turbo mode), no artifact file is written."""
        state = _make_state("architect")
        phase_def = MagicMock()

        with patch(
            "orchestrator.engine.run_architecture_fanout",
            new_callable=AsyncMock,
            return_value=None,
        ):
            result = await engine._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result is None
        artifact_path = workspace / "artifacts" / "architecture.json"
        assert not artifact_path.exists(), "Should not write when fan-out returns None"

    @pytest.mark.asyncio
    async def test_exception_does_not_write_artifact(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """When fan-out raises, no artifact file is written."""
        state = _make_state("architect")
        phase_def = MagicMock()

        with patch(
            "orchestrator.engine.run_architecture_fanout",
            new_callable=AsyncMock,
            side_effect=RuntimeError("coordinator exploded"),
        ):
            result = await engine._try_fanout_phase(
                "architect", phase_def, state, workspace, "Build feature"
            )

        assert result is None
        artifact_path = workspace / "artifacts" / "architecture.json"
        assert not artifact_path.exists(), "Should not write on exception"

    @pytest.mark.asyncio
    async def test_run_phase_validates_persisted_artifact(
        self, engine: OrchestratorEngine, workspace: Path
    ):
        """_run_phase can validate the artifact written by _try_fanout_phase."""
        state = _make_state("architect")
        expected_artifact = {"components": []}

        with patch.object(
            engine,
            "_try_fanout_phase",
            new_callable=AsyncMock,
            return_value=expected_artifact,
        ), patch.object(
            engine,
            "_validate_phase_artifacts",
            return_value={},
        ) as mock_validate:
            await engine._run_phase("architect", state, workspace, "Build feature")

        mock_validate.assert_called_once()
        assert state.phases["architect"].status == PhaseStatus.COMPLETED
