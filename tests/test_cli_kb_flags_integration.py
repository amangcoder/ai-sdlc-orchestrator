"""Integration tests for KB CLI flags flowing through to config and TASK-020."""

from __future__ import annotations

import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock
import argparse

from orchestrator.main import _build_parser
from orchestrator.config import load_config
from orchestrator.models import OrchestratorConfig


class TestCLIToConfigFlow:
    """Test that CLI flags flow through to OrchestratorConfig."""

    def test_kb_threshold_cli_to_config_flow(self, tmp_path):
        """Test that --kb-threshold value flows from CLI to config.knowledge.kb_threshold."""
        # Create a minimal config file
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        # Parse CLI arguments with --kb-threshold 0.85
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "0.85", "dummy feature"])

        # Load config (would happen in main())
        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        # Apply CLI values to config (simulating main() logic)
        if args.kb_threshold is not None:
            config.knowledge.kb_threshold = args.kb_threshold

        # Verify the value flowed through
        assert config.knowledge.kb_threshold == 0.85

    def test_skip_kb_check_cli_to_config_flow(self, tmp_path):
        """Test that --skip-kb-check flag flows from CLI to config.knowledge.skip_kb_check."""
        # Create a minimal config file
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        # Parse CLI arguments with --skip-kb-check
        parser = _build_parser()
        args = parser.parse_args(["--skip-kb-check", "dummy feature"])

        # Load config
        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        # Apply CLI values to config
        if args.skip_kb_check:
            config.knowledge.skip_kb_check = args.skip_kb_check

        # Verify the value flowed through
        assert config.knowledge.skip_kb_check is True

    def test_both_kb_flags_cli_to_config_flow(self, tmp_path):
        """Test that both KB flags flow through correctly."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        # Parse CLI arguments with both flags
        parser = _build_parser()
        args = parser.parse_args([
            "--kb-threshold", "0.75",
            "--skip-kb-check",
            "dummy feature"
        ])

        # Load config
        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        # Apply CLI values to config (simulating main() logic)
        if args.kb_threshold is not None:
            config.knowledge.kb_threshold = args.kb_threshold
        if args.skip_kb_check:
            config.knowledge.skip_kb_check = args.skip_kb_check

        # Verify both values flowed through
        assert config.knowledge.kb_threshold == 0.75
        assert config.knowledge.skip_kb_check is True

    def test_default_kb_values_preserved_when_no_cli_flags(self, tmp_path):
        """Test that default KB values are preserved when no flags provided."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        # Parse CLI arguments without KB flags
        parser = _build_parser()
        args = parser.parse_args(["dummy feature"])

        # Load config
        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        # Values should match defaults
        assert config.knowledge.kb_threshold == 0.6
        assert config.knowledge.skip_kb_check is False


class TestKBValuesReadyForTask020:
    """Test that KB values are properly stored and available for TASK-020 usage."""

    def test_config_provides_kb_threshold_for_run_knowledge_preflight(self, tmp_path):
        """Verify config stores kb_threshold for use in run_knowledge_preflight()."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "0.9", "dummy feature"])

        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        if args.kb_threshold is not None:
            config.knowledge.kb_threshold = args.kb_threshold

        # TASK-020 will use config.knowledge.kb_threshold as the threshold parameter
        # to run_knowledge_preflight(config, threshold=config.knowledge.kb_threshold, skip=...)
        assert hasattr(config, 'knowledge')
        assert hasattr(config.knowledge, 'kb_threshold')
        assert config.knowledge.kb_threshold == 0.9

    def test_config_provides_skip_kb_check_for_run_knowledge_preflight(self, tmp_path):
        """Verify config stores skip_kb_check for use in run_knowledge_preflight()."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        parser = _build_parser()
        args = parser.parse_args(["--skip-kb-check", "dummy feature"])

        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        if args.skip_kb_check:
            config.knowledge.skip_kb_check = args.skip_kb_check

        # TASK-020 will use config.knowledge.skip_kb_check as the skip parameter
        # to run_knowledge_preflight(config, threshold=..., skip=config.knowledge.skip_kb_check)
        assert hasattr(config, 'knowledge')
        assert hasattr(config.knowledge, 'skip_kb_check')
        assert config.knowledge.skip_kb_check is True

    def test_orchestrator_config_knowledge_config_can_be_passed_to_function(self, tmp_path):
        """Test that OrchestratorConfig and its knowledge field can be used as expected."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("""
workspace_dir: workspace
phases: {}
agents: {}
""")

        with patch('orchestrator.config.DEFAULT_CONFIG_PATH', config_file):
            config = load_config(config_file)

        # Simulate what TASK-020 will do
        # run_knowledge_preflight(config, threshold=config.knowledge.kb_threshold, skip=config.knowledge.skip_kb_check)
        config.knowledge.kb_threshold = 0.8
        config.knowledge.skip_kb_check = False

        # These should be passable to a function
        def mock_preflight(cfg: OrchestratorConfig, threshold: float, skip: bool):
            return {"threshold": threshold, "skip": skip}

        result = mock_preflight(config, config.knowledge.kb_threshold, config.knowledge.skip_kb_check)
        assert result["threshold"] == 0.8
        assert result["skip"] is False
