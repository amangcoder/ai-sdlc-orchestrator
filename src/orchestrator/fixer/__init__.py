"""Parallel fixer subpackage.

Provides issue clustering and (in sibling modules) the parallel fixer
dispatcher that fans out independent fix tasks to isolated git worktrees.
"""

from orchestrator.fixer.issue_clusterer import IssueCluster, cluster_issues
from orchestrator.fixer.parallel_dispatcher import (
    ParallelFixerResult,
    dispatch_parallel_fixers,
)

__all__ = [
    "IssueCluster",
    "ParallelFixerResult",
    "cluster_issues",
    "dispatch_parallel_fixers",
]
