"""Tests for the Build Verification phase added after Code Review."""

from __future__ import annotations

import pytest

from orchestrator.models import (
    ARTIFACT_MODELS,
    AgentRole,
    BuildVerificationReport,
    OrchestratorConfig,
    QAVerdict,
    WorkflowType,
)
from orchestrator.phases import (
    PHASE_DEFINITIONS,
    PROMPT_BUILDERS,
    build_build_verification_prompt,
)
from orchestrator.workflow_engine import WorkflowEngine
from orchestrator.workflows import _resolve_role, select_workflow


@pytest.fixture
def config() -> OrchestratorConfig:
    return OrchestratorConfig()


class TestBuildVerificationModel:
    def test_role_enum_present(self):
        assert AgentRole.BUILD_VERIFICATION_ENGINEER.value == "build_verification_engineer"

    def test_artifact_model_registered(self):
        assert ARTIFACT_MODELS["build_verification_report"] is BuildVerificationReport

    def test_pass_report_validates(self):
        report = BuildVerificationReport(
            install_succeeded=True,
            build_succeeded=True,
            health_check_status="passed",
            health_check_http_code=200,
            verdict=QAVerdict.PASS,
        )
        assert report.verdict == QAVerdict.PASS

    def test_fail_report_validates(self):
        report = BuildVerificationReport(
            install_succeeded=False,
            build_succeeded=False,
            health_check_status="failed",
            install_error="ENOENT",
            issues=["lockfile mismatch"],
            verdict=QAVerdict.FAIL,
        )
        assert report.verdict == QAVerdict.FAIL
        assert "lockfile mismatch" in report.issues


class TestBuildVerificationPhase:
    def test_phase_registered(self):
        assert "build_verification" in PHASE_DEFINITIONS
        phase = PHASE_DEFINITIONS["build_verification"]
        assert phase.agent_name == "build_verification_engineer"
        assert "build_verification_report" in phase.output_artifacts
        assert callable(phase.build_prompt)

    def test_role_to_prompt_builder_mapping(self):
        assert AgentRole.BUILD_VERIFICATION_ENGINEER in PROMPT_BUILDERS
        assert (
            PROMPT_BUILDERS[AgentRole.BUILD_VERIFICATION_ENGINEER]
            is build_build_verification_prompt
        )


class TestBuildVerificationPrompt:
    def test_includes_feature_request(self, tmp_workspace, config):
        prompt = build_build_verification_prompt("Add dark mode", tmp_workspace, config)
        assert "Add dark mode" in prompt

    def test_references_report_artifact(self, tmp_workspace, config):
        prompt = build_build_verification_prompt("Add dark mode", tmp_workspace, config)
        assert "build_verification_report.json" in prompt

    def test_references_review_artifact(self, tmp_workspace, config):
        prompt = build_build_verification_prompt("Add dark mode", tmp_workspace, config)
        assert "review.json" in prompt

    def test_mentions_install_build_health(self, tmp_workspace, config):
        prompt = build_build_verification_prompt("Add dark mode", tmp_workspace, config)
        lower = prompt.lower()
        assert "install" in lower
        assert "build" in lower
        assert "health" in lower

    def test_no_source_modification_directive(self, tmp_workspace, config):
        prompt = build_build_verification_prompt("Add dark mode", tmp_workspace, config)
        assert "do not modify" in prompt.lower()

    def test_renders_stack_info(self, tmp_workspace, config):
        stack_info = {
            "framework": "nextjs",
            "language": "typescript",
            "package_manager": "pnpm",
            "build_command": "pnpm build",
            "dev_server_command": "pnpm dev",
            "port": 3000,
            "health_check_path": "/api/health",
        }
        prompt = build_build_verification_prompt(
            "Add dark mode", tmp_workspace, config, task_data={"stack_info": stack_info}
        )
        assert "nextjs" in prompt
        assert "pnpm build" in prompt
        assert "/api/health" in prompt


class TestWorkflowOrdering:
    @pytest.mark.parametrize(
        "workflow_type",
        [WorkflowType.FEATURE_DEVELOPMENT, WorkflowType.BUGFIX, WorkflowType.REFACTOR],
    )
    def test_build_verification_between_review_and_qa(self, workflow_type):
        wf = select_workflow(workflow_type)
        names = [s.name for s in wf.steps]
        assert "Code Review" in names
        assert "Build Verification" in names
        assert "QA" in names
        review_idx = names.index("Code Review")
        bv_idx = names.index("Build Verification")
        qa_idx = names.index("QA")
        assert review_idx < bv_idx < qa_idx

    @pytest.mark.parametrize(
        "workflow_type",
        [WorkflowType.FEATURE_DEVELOPMENT, WorkflowType.BUGFIX, WorkflowType.REFACTOR],
    )
    def test_build_verification_routes_to_implementation_on_fail(self, workflow_type):
        wf = select_workflow(workflow_type)
        bv = next(s for s in wf.steps if s.name == "Build Verification")
        assert bv.on_fail == "Implementation"
        assert bv.agent_role == AgentRole.BUILD_VERIFICATION_ENGINEER
        assert "build_verification_report" in bv.outputs


class TestRoleResolution:
    @pytest.mark.parametrize(
        "alias",
        [
            "build_verification_engineer",
            "build verification engineer",
            "build verification",
            "build verifier",
        ],
    )
    def test_resolves_aliases(self, alias):
        assert _resolve_role(alias.lower(), "step") == AgentRole.BUILD_VERIFICATION_ENGINEER


class TestVerdictGate:
    def test_report_in_verdict_artifacts_map(self):
        assert "build_verification_report" in WorkflowEngine._VERDICT_ARTIFACTS
        assert WorkflowEngine._VERDICT_ARTIFACTS["build_verification_report"] == "verdict"

    def test_fail_verdict_is_failing(self):
        failing = WorkflowEngine._FAILING_VERDICTS["build_verification_report"]
        assert QAVerdict.FAIL.value in failing
        assert QAVerdict.PASS.value not in failing
