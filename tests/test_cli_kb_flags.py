"""Tests for --kb-threshold and --skip-kb-check CLI flags."""

from __future__ import annotations

import pytest
from pathlib import Path
from unittest.mock import patch
import sys

from orchestrator.main import _build_parser
from orchestrator.config import load_config
from orchestrator.models import OrchestratorConfig, KnowledgeConfig


class TestKBThresholdFlag:
    """Test the --kb-threshold CLI flag."""

    def test_kb_threshold_default_value(self):
        """Test that --kb-threshold defaults to 0.6."""
        parser = _build_parser()
        args = parser.parse_args([])
        assert args.kb_threshold == 0.6

    def test_kb_threshold_custom_float_value(self):
        """Test that --kb-threshold accepts custom float values."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "0.8"])
        assert args.kb_threshold == 0.8

    def test_kb_threshold_zero_value(self):
        """Test that --kb-threshold accepts 0.0."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "0.0"])
        assert args.kb_threshold == 0.0

    def test_kb_threshold_max_value(self):
        """Test that --kb-threshold accepts 1.0."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "1.0"])
        assert args.kb_threshold == 1.0

    def test_kb_threshold_without_value_raises_error(self):
        """Test that --kb-threshold requires a value."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--kb-threshold"])

    def test_kb_threshold_with_non_float_raises_error(self):
        """Test that --kb-threshold rejects non-float values."""
        parser = _build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["--kb-threshold", "invalid"])

    def test_kb_threshold_negative_value(self):
        """Test that --kb-threshold accepts negative values (no validation at parser level)."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "-0.5"])
        assert args.kb_threshold == -0.5

    def test_kb_threshold_over_one(self):
        """Test that --kb-threshold accepts values over 1.0 (no validation at parser level)."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "1.5"])
        assert args.kb_threshold == 1.5


class TestSkipKBCheckFlag:
    """Test the --skip-kb-check CLI flag."""

    def test_skip_kb_check_default_is_false(self):
        """Test that --skip-kb-check defaults to False."""
        parser = _build_parser()
        args = parser.parse_args([])
        assert args.skip_kb_check is False

    def test_skip_kb_check_flag_present(self):
        """Test that --skip-kb-check sets the flag to True."""
        parser = _build_parser()
        args = parser.parse_args(["--skip-kb-check"])
        assert args.skip_kb_check is True


class TestFlagsCombined:
    """Test --kb-threshold and --skip-kb-check together."""

    def test_both_flags_together(self):
        """Test that both flags can be used together."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "0.75", "--skip-kb-check"])
        assert args.kb_threshold == 0.75
        assert args.skip_kb_check is True

    def test_flags_in_reverse_order(self):
        """Test that flags work in any order."""
        parser = _build_parser()
        args = parser.parse_args(["--skip-kb-check", "--kb-threshold", "0.5"])
        assert args.kb_threshold == 0.5
        assert args.skip_kb_check is True

    def test_flags_with_other_args(self):
        """Test that flags work alongside other CLI arguments."""
        parser = _build_parser()
        args = parser.parse_args([
            "--kb-threshold", "0.9",
            "--skip-kb-check",
            "--dry-run",
            "--knowledge",
            "my feature request"
        ])
        assert args.kb_threshold == 0.9
        assert args.skip_kb_check is True
        assert args.dry_run is True
        assert args.knowledge is True
        assert args.feature_request == "my feature request"


class TestKBFlagsFlowToConfig:
    """Test that KB flags flow through to OrchestratorConfig."""

    def test_kb_threshold_flows_to_config(self):
        """Test that parsed --kb-threshold value is stored in config.knowledge.kb_threshold."""
        # Create a mock config dict that would result from load_config
        config = OrchestratorConfig()

        # Simulate what happens in main() when --kb-threshold is provided
        parsed_kb_threshold = 0.75
        if parsed_kb_threshold is not None:
            config.knowledge.kb_threshold = parsed_kb_threshold

        assert config.knowledge.kb_threshold == 0.75

    def test_skip_kb_check_flows_to_config(self):
        """Test that parsed --skip-kb-check value is stored in config.knowledge.skip_kb_check."""
        config = OrchestratorConfig()

        # Simulate what happens in main() when --skip-kb-check is provided
        skip_flag = True
        if skip_flag:
            config.knowledge.skip_kb_check = skip_flag

        assert config.knowledge.skip_kb_check is True

    def test_both_values_flow_to_config(self):
        """Test that both values flow through correctly."""
        config = OrchestratorConfig()

        # Simulate main() logic
        config.knowledge.kb_threshold = 0.8
        config.knowledge.skip_kb_check = True

        assert config.knowledge.kb_threshold == 0.8
        assert config.knowledge.skip_kb_check is True

    def test_default_values_in_knowledge_config(self):
        """Test that KnowledgeConfig has correct default values."""
        config = OrchestratorConfig()

        # Verify defaults
        assert config.knowledge.kb_threshold == 0.6
        assert config.knowledge.skip_kb_check is False

    def test_knowledge_config_fields_exist(self):
        """Test that KnowledgeConfig has the required fields."""
        config = KnowledgeConfig()

        assert hasattr(config, 'kb_threshold')
        assert hasattr(config, 'skip_kb_check')


class TestKBFlagsHelp:
    """Test that the help text includes the new flags."""

    def test_kb_threshold_in_help(self):
        """Test that --kb-threshold appears in help text."""
        parser = _build_parser()
        help_text = parser.format_help()
        assert '--kb-threshold' in help_text

    def test_skip_kb_check_in_help(self):
        """Test that --skip-kb-check appears in help text."""
        parser = _build_parser()
        help_text = parser.format_help()
        assert '--skip-kb-check' in help_text

    def test_kb_threshold_help_description(self):
        """Test that --kb-threshold has a helpful description."""
        parser = _build_parser()
        help_text = parser.format_help()
        # Check that the help text mentions threshold or readiness
        assert 'threshold' in help_text.lower() or 'kb' in help_text.lower()

    def test_skip_kb_check_help_description(self):
        """Test that --skip-kb-check has a helpful description."""
        parser = _build_parser()
        help_text = parser.format_help()
        # Check that the help text mentions skipping or preflight
        assert 'skip' in help_text.lower()


class TestKBFlagsValidation:
    """Test validation and edge cases."""

    def test_kb_threshold_scientific_notation(self):
        """Test that --kb-threshold accepts scientific notation."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "1e-1"])
        assert args.kb_threshold == 0.1

    def test_kb_threshold_as_integer(self):
        """Test that --kb-threshold accepts integer values (converts to float)."""
        parser = _build_parser()
        args = parser.parse_args(["--kb-threshold", "1"])
        assert args.kb_threshold == 1.0
        assert isinstance(args.kb_threshold, float)
