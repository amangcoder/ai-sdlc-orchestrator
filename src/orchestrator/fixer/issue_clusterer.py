"""Issue clustering for parallel fixer dispatch.

Groups a flat list of issues into independent ``IssueCluster`` objects using a
union-find (disjoint-set) algorithm.  Two issues are placed in the same cluster
when they share at least one common *non-None* ``file_path`` value.

The module is intentionally pure-Python and synchronous, and only imports from
the standard library so that it can be used early in the pipeline without any
heavy dependencies.
"""

from __future__ import annotations

from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Public data type
# ---------------------------------------------------------------------------

@dataclass
class IssueCluster:
    """A group of issues that share at least one common file reference.

    Attributes:
        cluster_id: A stable string identifier for this cluster, e.g. ``"0"``.
        issues:     All issue objects assigned to this cluster.
        files:      The union of all non-None file paths referenced by the
                    issues in this cluster.  Immutable (frozenset) so that it
                    is safe to pass across threads.
    """

    cluster_id: str
    issues: list = field(default_factory=list)
    files: frozenset = field(default_factory=frozenset)


# ---------------------------------------------------------------------------
# Union-find helpers (path-compressed, union-by-rank)
# ---------------------------------------------------------------------------

def _make_uf(n: int) -> tuple[list[int], list[int]]:
    """Return (parent, rank) arrays for *n* elements."""
    return list(range(n)), [0] * n


def _find(parent: list[int], i: int) -> int:
    """Return the root of *i*'s set, applying path compression."""
    while parent[i] != i:
        parent[i] = parent[parent[i]]   # path halving
        i = parent[i]
    return i


def _union(parent: list[int], rank: list[int], a: int, b: int) -> None:
    """Merge the sets containing *a* and *b* (union by rank)."""
    ra, rb = _find(parent, a), _find(parent, b)
    if ra == rb:
        return
    if rank[ra] < rank[rb]:
        ra, rb = rb, ra
    parent[rb] = ra
    if rank[ra] == rank[rb]:
        rank[ra] += 1


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def cluster_issues(issues: list) -> list[IssueCluster]:
    """Group *issues* into independent clusters based on shared file paths.

    The algorithm:

    1. Extract ``file_path`` from each issue via ``getattr(issue,
       'file_path', None)``.
    2. Build an inverted index: ``file_path -> [issue_indices]``.
    3. Run union-find over issue indices: any two issues that reference the
       same file are unioned into the same set.
    4. Collect disjoint sets into :class:`IssueCluster` instances.

    Degenerate cases:

    * Empty input → returns ``[]``.
    * All issues have ``file_path=None`` → returns a single cluster containing
      every issue (safe degradation; a single fixer handles them all).

    Args:
        issues: Any flat list of objects that optionally carry a ``file_path``
                attribute.  The list is not mutated.

    Returns:
        A list of :class:`IssueCluster` objects, one per disjoint set of
        related issues.  The list is ordered by ascending ``cluster_id``
        (i.e. insertion order of the first member of each set).
    """
    if not issues:
        return []

    n = len(issues)
    parent, rank = _make_uf(n)

    # Build file → [indices] index and union all issues that share a file
    file_to_indices: dict[str, list[int]] = {}
    for idx, issue in enumerate(issues):
        fp = getattr(issue, "file_path", None)
        if fp is None:
            continue
        if fp not in file_to_indices:
            file_to_indices[fp] = []
        else:
            # Union this issue with the first issue that referenced the same file
            _union(parent, rank, file_to_indices[fp][0], idx)
        file_to_indices[fp].append(idx)

    if not file_to_indices:
        return [IssueCluster(cluster_id='0', issues=list(issues), files=frozenset())]

    # Collect indices into their root's bucket, preserving insertion order
    root_to_indices: dict[int, list[int]] = {}
    for idx in range(n):
        root = _find(parent, idx)
        if root not in root_to_indices:
            root_to_indices[root] = []
        root_to_indices[root].append(idx)

    # Build IssueCluster objects
    clusters: list[IssueCluster] = []
    for cluster_id, (root, indices) in enumerate(root_to_indices.items()):
        cluster_issues_list = [issues[i] for i in indices]
        cluster_files: frozenset = frozenset(
            fp
            for i in indices
            for fp in [getattr(issues[i], "file_path", None)]
            if fp is not None
        )
        clusters.append(
            IssueCluster(
                cluster_id=str(cluster_id),
                issues=cluster_issues_list,
                files=cluster_files,
            )
        )

    return clusters
