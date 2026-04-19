"""Graphify knowledge graph builder — runs Graphify before AICoder knowledge build.

When enabled, this module invokes Graphify's tree-sitter AST pass on the target
project to produce .graphify/graph.json and GRAPH_REPORT.md. AICoder's Phase 8.5
(graphify-phase.ts) then picks up these files during the knowledge build and
merges them into .knowledge/graph/{nodes,edges}.json automatically.

The orchestrator only needs to:
1. Call build_graphify() BEFORE build_knowledge()
2. AICoder handles the rest (merge, dedup, architecture enrichment)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Well-known locations to search for Graphify installation
_GRAPHIFY_SEARCH_PATHS = [
    "../graphify",
    "../../graphify",
    "../Graphify",
    "../../Graphify",
]

# Orchestrator package root (e.g. ~/Projects/Orchestrator)
_ORCHESTRATOR_ROOT = Path(__file__).resolve().parents[2]


@dataclass
class GraphifyResult:
    """Result from building Graphify graph data."""
    success: bool
    graph_root: Path | None = None
    build_time_ms: float = 0.0
    node_count: int = 0
    edge_count: int = 0
    error: str | None = None


def _find_graphify(configured_path: str, project_root: Path) -> Path | None:
    """Locate the Graphify installation directory."""
    if configured_path:
        p = Path(configured_path).resolve()
        if _is_graphify_dir(p):
            return p
        logger.warning("Configured graphify_path not found: %s", configured_path)

    # Auto-detect from well-known sibling locations
    search_roots = [project_root]
    if _ORCHESTRATOR_ROOT != project_root:
        search_roots.append(_ORCHESTRATOR_ROOT)

    for root in search_roots:
        for rel in _GRAPHIFY_SEARCH_PATHS:
            candidate = (root / rel).resolve()
            if _is_graphify_dir(candidate):
                return candidate

    return None


def _is_graphify_dir(path: Path) -> bool:
    """Check if a directory looks like a Graphify installation."""
    if not path.is_dir():
        return False
    # Check for package.json with graphify name
    pkg_json = path / "package.json"
    if pkg_json.exists():
        try:
            pkg = json.loads(pkg_json.read_text())
            name = pkg.get("name", "").lower()
            if "graphify" in name:
                return True
            scripts = pkg.get("scripts", {})
            if "graphify" in scripts or "build-graph" in scripts:
                return True
        except (json.JSONDecodeError, OSError):
            pass
    # Check for Python graphify package
    for marker in ("pyproject.toml", "setup.py"):
        marker_path = path / marker
        if marker_path.exists():
            try:
                if "graphify" in marker_path.read_text().lower():
                    return True
            except OSError:
                pass
    return False


def _graph_is_fresh(project_root: Path, output_dir: str, max_age_minutes: int) -> bool:
    """Check if Graphify output is recent enough to skip rebuilding."""
    graph_json = project_root / output_dir / "graph.json"
    if not graph_json.exists():
        return False
    try:
        mtime = datetime.fromtimestamp(graph_json.stat().st_mtime, tz=timezone.utc)
        age_minutes = (datetime.now(timezone.utc) - mtime).total_seconds() / 60
        return age_minutes < max_age_minutes
    except OSError:
        return False


def _read_graph_stats(graph_dir: Path) -> dict[str, int]:
    """Read node/edge counts from Graphify's graph.json."""
    graph_json = graph_dir / "graph.json"
    if not graph_json.exists():
        return {}
    try:
        data = json.loads(graph_json.read_text())
        nodes = data.get("nodes", [])
        edges = data.get("edges", data.get("links", data.get("relationships", [])))
        return {"nodes": len(nodes), "edges": len(edges)}
    except (json.JSONDecodeError, OSError):
        return {}


def _build_graphify_command(
    graphify_dir: Path,
    project_root: Path,
    output_dir: str,
) -> list[str] | None:
    """Determine the command to invoke Graphify."""
    pkg_json = graphify_dir / "package.json"
    if pkg_json.exists():
        try:
            pkg = json.loads(pkg_json.read_text())
            scripts = pkg.get("scripts", {})
            bin_entries = pkg.get("bin", {})

            for script_name in ("build-graph", "graphify", "build"):
                if script_name in scripts:
                    return [
                        "npx", "run", script_name,
                        "--root", str(project_root),
                        "--output", str(project_root / output_dir),
                    ]

            if bin_entries:
                bin_name = list(bin_entries.keys())[0] if isinstance(bin_entries, dict) else "graphify"
                return [
                    "npx", str(bin_name),
                    "--root", str(project_root),
                    "--output", str(project_root / output_dir),
                ]

            for entry in ("src/index.ts", "src/cli.ts", "index.ts"):
                if (graphify_dir / entry).exists():
                    return [
                        "npx", "tsx", str(graphify_dir / entry),
                        "--root", str(project_root),
                        "--output", str(project_root / output_dir),
                    ]
        except (json.JSONDecodeError, OSError):
            pass

    for entry in ("graphify/__main__.py", "graphify/cli.py", "cli.py"):
        if (graphify_dir / entry).exists():
            return [
                "python", "-m", "graphify" if "graphify/" in entry else str(graphify_dir / entry),
                "--root", str(project_root),
                "--output", str(project_root / output_dir),
            ]

    return None


async def build_graphify(
    project_root: Path,
    graphify_path: str = "",
    timeout_seconds: int = 120,
    skip_if_fresh_minutes: int = 60,
    output_dir: str = ".graphify",
) -> GraphifyResult:
    """Build Graphify knowledge graph for the target project.

    Produces .graphify/graph.json and GRAPH_REPORT.md. AICoder's Phase 8.5
    will pick these up during the subsequent knowledge build.

    Skips if output is fresh enough.
    """
    graph_dir = project_root / output_dir

    # Skip if fresh
    if _graph_is_fresh(project_root, output_dir, skip_if_fresh_minutes):
        logger.info("Graphify output is fresh (< %dm old), skipping rebuild", skip_if_fresh_minutes)
        stats = _read_graph_stats(graph_dir)
        return GraphifyResult(
            success=True,
            graph_root=graph_dir,
            build_time_ms=0,
            node_count=stats.get("nodes", 0),
            edge_count=stats.get("edges", 0),
        )

    graphify_dir = _find_graphify(graphify_path, project_root)
    if graphify_dir is None:
        return GraphifyResult(
            success=False,
            error=(
                "Graphify installation not found. Set graphify.graphify_path in config "
                "or install Graphify as a sibling directory."
            ),
        )

    cmd = _build_graphify_command(graphify_dir, project_root, output_dir)
    if not cmd:
        return GraphifyResult(
            success=False,
            error=f"Could not determine how to invoke Graphify from {graphify_dir}",
        )

    start = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(graphify_dir),
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        proc.kill()
        return GraphifyResult(
            success=False,
            error=f"Graphify build timed out after {timeout_seconds}s",
        )
    except FileNotFoundError:
        return GraphifyResult(
            success=False,
            error="Graphify command not found. Ensure Node.js/Python is installed.",
        )
    except OSError as e:
        return GraphifyResult(
            success=False,
            error=f"Failed to run Graphify build: {e}",
        )

    build_time_ms = (time.monotonic() - start) * 1000

    if proc.returncode != 0:
        error_text = stderr.decode()[:500] if stderr else "Unknown error"
        return GraphifyResult(
            success=False,
            error=f"Graphify build failed (exit {proc.returncode}): {error_text}",
        )

    if not (graph_dir / "graph.json").exists():
        return GraphifyResult(
            success=False,
            error=f"Graphify completed but graph.json not found at {graph_dir}",
        )

    stats = _read_graph_stats(graph_dir)
    logger.info(
        "Graphify built in %.0fms (%d nodes, %d edges)",
        build_time_ms, stats.get("nodes", 0), stats.get("edges", 0),
    )

    return GraphifyResult(
        success=True,
        graph_root=graph_dir,
        build_time_ms=build_time_ms,
        node_count=stats.get("nodes", 0),
        edge_count=stats.get("edges", 0),
    )
