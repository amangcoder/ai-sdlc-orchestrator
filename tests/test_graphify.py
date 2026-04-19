"""Unit tests for src/orchestrator/graphify.py.

Covers:
- Graphify installation detection
- Freshness checking (skip if graph is recent)
- Graph stats reading
- Command building for various project types
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from orchestrator.graphify import (
    GraphifyResult,
    _build_graphify_command,
    _find_graphify,
    _graph_is_fresh,
    _is_graphify_dir,
    _read_graph_stats,
)


# ---------------------------------------------------------------------------
# Installation detection tests
# ---------------------------------------------------------------------------

class TestFindGraphify:

    def test_configured_path_valid(self, tmp_path: Path) -> None:
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        (graphify_dir / "package.json").write_text(json.dumps({"name": "graphify"}))

        result = _find_graphify(str(graphify_dir), tmp_path)
        assert result == graphify_dir.resolve()

    def test_configured_path_invalid(self, tmp_path: Path) -> None:
        result = _find_graphify("/nonexistent/path", tmp_path)
        assert result is None

    def test_auto_detect_sibling(self, tmp_path: Path) -> None:
        project = tmp_path / "myproject"
        project.mkdir()
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        (graphify_dir / "package.json").write_text(json.dumps({"name": "graphify-v4"}))

        result = _find_graphify("", project)
        assert result == graphify_dir.resolve()

    def test_not_found(self, tmp_path: Path) -> None:
        project = tmp_path / "myproject"
        project.mkdir()
        result = _find_graphify("", project)
        assert result is None


class TestIsGraphifyDir:

    def test_node_package(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text(json.dumps({"name": "graphify"}))
        assert _is_graphify_dir(tmp_path) is True

    def test_node_package_with_script(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text(
            json.dumps({"name": "my-tool", "scripts": {"graphify": "node src/index.js"}})
        )
        assert _is_graphify_dir(tmp_path) is True

    def test_pyproject_toml(self, tmp_path: Path) -> None:
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "graphify"\n')
        assert _is_graphify_dir(tmp_path) is True

    def test_not_graphify(self, tmp_path: Path) -> None:
        (tmp_path / "package.json").write_text(json.dumps({"name": "something-else"}))
        assert _is_graphify_dir(tmp_path) is False

    def test_nonexistent_dir(self, tmp_path: Path) -> None:
        assert _is_graphify_dir(tmp_path / "nope") is False


# ---------------------------------------------------------------------------
# Freshness check tests
# ---------------------------------------------------------------------------

class TestFreshnessCheck:

    def test_no_graph_file(self, tmp_path: Path) -> None:
        assert _graph_is_fresh(tmp_path, ".graphify", 60) is False

    def test_fresh_graph(self, tmp_path: Path) -> None:
        graph_dir = tmp_path / ".graphify"
        graph_dir.mkdir()
        (graph_dir / "graph.json").write_text("{}")
        assert _graph_is_fresh(tmp_path, ".graphify", 60) is True

    def test_stale_graph(self, tmp_path: Path) -> None:
        graph_dir = tmp_path / ".graphify"
        graph_dir.mkdir()
        graph_file = graph_dir / "graph.json"
        graph_file.write_text("{}")
        old_time = time.time() - 7200  # 2 hours ago
        os.utime(graph_file, (old_time, old_time))
        assert _graph_is_fresh(tmp_path, ".graphify", 60) is False


# ---------------------------------------------------------------------------
# Graph stats tests
# ---------------------------------------------------------------------------

class TestReadGraphStats:

    def test_valid_graph(self, tmp_path: Path) -> None:
        data = {
            "nodes": [{"id": "a"}, {"id": "b"}, {"id": "c"}],
            "edges": [{"source": "a", "target": "b"}],
        }
        (tmp_path / "graph.json").write_text(json.dumps(data))
        stats = _read_graph_stats(tmp_path)
        assert stats == {"nodes": 3, "edges": 1}

    def test_alternative_edge_key(self, tmp_path: Path) -> None:
        data = {
            "nodes": [{"id": "a"}],
            "links": [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}],
        }
        (tmp_path / "graph.json").write_text(json.dumps(data))
        stats = _read_graph_stats(tmp_path)
        assert stats["edges"] == 2

    def test_missing_file(self, tmp_path: Path) -> None:
        stats = _read_graph_stats(tmp_path)
        assert stats == {}

    def test_invalid_json(self, tmp_path: Path) -> None:
        (tmp_path / "graph.json").write_text("not json")
        stats = _read_graph_stats(tmp_path)
        assert stats == {}


# ---------------------------------------------------------------------------
# Command building tests
# ---------------------------------------------------------------------------

class TestBuildCommand:

    def test_node_with_build_graph_script(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        (graphify_dir / "package.json").write_text(
            json.dumps({"name": "graphify", "scripts": {"build-graph": "tsx src/cli.ts"}})
        )
        cmd = _build_graphify_command(graphify_dir, project, ".graphify")
        assert cmd is not None
        assert "build-graph" in cmd

    def test_node_with_bin_entry(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        (graphify_dir / "package.json").write_text(
            json.dumps({"name": "graphify", "bin": {"graphify": "dist/cli.js"}})
        )
        cmd = _build_graphify_command(graphify_dir, project, ".graphify")
        assert cmd is not None
        assert "graphify" in cmd

    def test_node_with_ts_entry(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        (graphify_dir / "package.json").write_text(json.dumps({"name": "graphify"}))
        (graphify_dir / "src").mkdir()
        (graphify_dir / "src" / "index.ts").write_text("// entry")
        cmd = _build_graphify_command(graphify_dir, project, ".graphify")
        assert cmd is not None
        assert "tsx" in cmd

    def test_python_module(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        (graphify_dir / "graphify").mkdir()
        (graphify_dir / "graphify" / "__main__.py").write_text("# entry")
        cmd = _build_graphify_command(graphify_dir, project, ".graphify")
        assert cmd is not None
        assert "python" in cmd

    def test_no_entry_point(self, tmp_path: Path) -> None:
        project = tmp_path / "project"
        project.mkdir()
        graphify_dir = tmp_path / "graphify"
        graphify_dir.mkdir()
        cmd = _build_graphify_command(graphify_dir, project, ".graphify")
        assert cmd is None
