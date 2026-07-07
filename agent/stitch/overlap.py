"""Structural-overlap scoring for transfer functions.

Given a candidate transformer and a "family" of sibling transformers (e.g. the
additive ops Add/Sub/AddNsw/AvgFloorU/...), this measures how much of the
candidate's structure recurs across the family. The intent is to give agents a
concrete, in-loop signal for *modularity/reusability* alongside the existing
soundness/precision scores: code that is built from idioms the rest of the
family already uses is code that can be factored into shared library functions.

The metric reuses the existing stitch DAG + matcher machinery:

- A candidate is converted to a DAG (one root per returned value).
- For each *instruction* vertex (non-leaf, non-block-argument, and not one of
  the structural boilerplate ops in `EXCLUDED_OP_TYPES`, i.e. get/make), we
  build the subtree rooted there truncated to depth `D` and turn the frontier
  into wildcard leaves. This is the local idiom around that vertex.
- We ask the matcher whether that idiom occurs anywhere in any family member.
- `coverage` is the fraction of candidate instructions whose local idiom recurs
  in the family. `max_shared_pattern` is the size of the single largest rooted
  subtree of the candidate that still matches some family member.

Higher coverage == more structural overlap == more reusable/convergent.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from agent.stitch.converter import mlir_program_to_dags
from agent.stitch.matcher import match
from agent.stitch.search import _is_excluded_vertex, _pattern_key
from agent.stitch.util import DAG, Opcode, Vertex, iter_vertices

DEFAULT_DEPTH = 2
DEFAULT_THRESHOLD = 3


def _truncate(v: Vertex, depth: int) -> Vertex:
    """Build a fresh pattern Vertex: the subtree rooted at `v` cut off at `depth`.

    The root keeps its opcode; everything past `depth` becomes a wildcard leaf
    (which the matcher treats as "matches any subtree"). Arity-0 instruction
    nodes (e.g. constants) keep their opcode and zero args, so a constant's
    identity is preserved rather than collapsed to a wildcard.
    """
    if v.opcode == Opcode.leaf() or depth <= 0:
        return Vertex(opcode=Opcode.leaf())
    return Vertex(opcode=v.opcode, args=[_truncate(a, depth - 1) for a in v.args])


def _pattern_size(root: Vertex) -> int:
    """Number of non-leaf (opcode-bearing) vertices in a pattern."""
    return sum(1 for v in iter_vertices(root) if v.opcode != Opcode.leaf())


def _height(v: Vertex) -> int:
    """Longest path (in edges) from `v` down to a leaf/argument."""
    if v.opcode == Opcode.leaf() or not v.args:
        return 0
    return 1 + max(_height(a) for a in v.args)


def _matches_family(pattern_root: Vertex, family: list[DAG], threshold: int) -> bool:
    pattern = DAG(root=pattern_root)
    return sum(bool(match(fam, pattern)) for fam in family) >= threshold


def _deepest_match(v: Vertex, family: list[DAG], threshold: int) -> int:
    """Deepest `d >= 1` for which v's depth-`d` neighborhood matches some family
    member. Returns 0 if not even the bare opcode (`d == 1`) occurs in the family.
    """
    best = 0
    max_depth = max(1, _height(v))
    for d in range(1, max_depth + 1):
        if _matches_family(_truncate(v, d), family, threshold):
            best = d
        else:
            break
    return best


def _instruction_vertices(dag: DAG) -> list[Vertex]:
    """Vertices that count as 'instructions': everything except leaves,
    block-arguments, and the structural boilerplate ops (get/make)."""
    return [v for v in iter_vertices(dag.root) if not _is_excluded_vertex(v)]


def _dags_from_program(program: str) -> list[DAG]:
    """All function DAGs in an MLIR program string (empty list on parse failure)."""
    try:
        return list(mlir_program_to_dags(program).values())
    except Exception:
        return []


def _shingles(dag: DAG, depth: int) -> Counter[str]:
    """Multiset of depth-`depth` rooted subtree signatures, one per instruction vertex."""
    bag: Counter[str] = Counter()
    for v in _instruction_vertices(dag):
        bag[_pattern_key(_truncate(v, depth))] += 1
    return bag


def _weighted_jaccard(a: Counter[str], b: Counter[str]) -> float:
    keys = set(a) | set(b)
    if not keys:
        return 0.0
    inter = sum(min(a[k], b[k]) for k in keys)
    union = sum(max(a[k], b[k]) for k in keys)
    return inter / union


def _program_shingles(program: str, depth: int) -> Counter[str]:
    """Pooled depth-`depth` shingle multiset over every function in a program."""
    bag: Counter[str] = Counter()
    for dag in _dags_from_program(program):
        bag += _shingles(dag, depth)
    return bag


def overlap_by_sibling(
    candidate_mlir: str, family_mlir: list[str], depth: int = 2
) -> list[float]:
    """Structural overlap between the candidate and each family member.

    Returns one score per entry in `family_mlir` (aligned by index): the weighted
    Jaccard of their depth-`depth` subtree-shingle multisets, each in [0, 1]. Returns
    an empty list if the candidate MLIR cannot be parsed (distinct from a family
    member legitimately scoring 0.0).
    """
    cand = _dags_from_program(candidate_mlir)
    if not cand:
        return []
    c_bag = _shingles(cand[0], depth)
    return [
        _weighted_jaccard(c_bag, _program_shingles(prog, depth)) for prog in family_mlir
    ]


def symmetric_overlap(
    candidate_mlir: str, family_mlir: list[str], depth: int = 2
) -> float:
    """Mean structural overlap of the candidate against the family.

    The mean of `overlap_by_sibling`; 0.0 when there is nothing to compare against
    (empty family) or the candidate fails to parse.
    """
    scores = overlap_by_sibling(candidate_mlir, family_mlir, depth)
    return sum(scores) / len(scores) if scores else 0.0


@dataclass
class VertexOverlap:
    """Per-instruction record, for actionable feedback."""

    opcode: str
    deepest_match: int  # 0 = idiom absent from family
    covered: bool


@dataclass
class OverlapReport:
    coverage: float  # fraction of candidate instructions whose idiom recurs in family
    total_instructions: int
    covered_instructions: int
    max_shared_pattern: int  # nodes in the largest candidate subtree found in family
    opcode_jaccard: float  # set Jaccard of opcodes, candidate vs family
    orphan_opcodes: list[str]  # candidate opcodes used by no family member
    depth: int
    per_vertex: list[VertexOverlap] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return self.total_instructions == 0


def score_overlap(
    candidate_mlir: str,
    family_mlir: list[str],
    depth: int,
    threshold: int,
) -> OverlapReport:
    """Score the structural overlap of `candidate_mlir` against `family_mlir`.

    `family_mlir` is a list of sibling transformer programs (the other ops in
    the same family). `depth` controls how much local context must match: depth
    1 is "same opcode is used somewhere in the family", depth 2 (default) is
    "this op applied to these kinds of operands recurs in the family", etc.
    """
    candidate_dags = _dags_from_program(candidate_mlir)
    if not candidate_dags:
        return OverlapReport(0.0, 0, 0, 0, 0.0, [], depth)
    # A candidate program is normally a single transfer function.
    candidate = candidate_dags[0]

    family: list[DAG] = []
    for prog in family_mlir:
        family.extend(_dags_from_program(prog))

    instrs = _instruction_vertices(candidate)
    if not family or not instrs:
        return OverlapReport(0.0, len(instrs), 0, 0, 0.0, [], depth)

    per_vertex: list[VertexOverlap] = []
    covered = 0
    max_shared = 0
    orphan: Counter[str] = Counter()

    for v in instrs:
        deepest = _deepest_match(v, family, threshold)
        required = min(depth, max(1, _height(v)))
        is_covered = deepest >= required
        if is_covered:
            covered += 1
        if deepest == 0:
            orphan[v.opcode.key] += 1
        if deepest > 0:
            max_shared = max(max_shared, _pattern_size(_truncate(v, deepest)))
        per_vertex.append(VertexOverlap(v.opcode.key, deepest, is_covered))

    cand_ops = {v.opcode for v in instrs}
    fam_ops = {v.opcode for fam in family for v in _instruction_vertices(fam)}
    union = cand_ops | fam_ops
    jaccard = len(cand_ops & fam_ops) / len(union) if union else 0.0

    return OverlapReport(
        coverage=covered / len(instrs),
        total_instructions=len(instrs),
        covered_instructions=covered,
        max_shared_pattern=max_shared,
        opcode_jaccard=jaccard,
        orphan_opcodes=[op for op, _ in orphan.most_common()],
        depth=depth,
        per_vertex=per_vertex,
    )


def format_overlap_report(report: OverlapReport) -> str:
    """One-line summary plus an actionable note, suitable for an agent tool."""
    if report.empty:
        return "Overlap: n/a (no instructions or no family to compare against)."

    pct = round(report.coverage * 100, 1)
    lines = [
        f"Overlap: {pct}% "
        f"({report.covered_instructions}/{report.total_instructions} instructions "
        f"share structure with the family at depth {report.depth}); "
        f"largest shared pattern: {report.max_shared_pattern} ops; "
        f"opcode overlap (Jaccard): {round(report.opcode_jaccard * 100, 1)}%."
    ]
    if report.orphan_opcodes:
        lines.append(
            "Orphan ops (used by no family member — candidates for refactor or "
            "removal): " + ", ".join(report.orphan_opcodes) + "."
        )
    return "\n".join(lines)


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Score a transformer's structural overlap with a family."
    )
    parser.add_argument("candidate", help="path to candidate transformer .mlir")
    parser.add_argument("family", nargs="+", help="paths to sibling transformer .mlir")
    parser.add_argument(
        "--depth",
        type=int,
        default=DEFAULT_DEPTH,
        help="minimum depth for a pattern to count",
    )
    parser.add_argument(
        "--match-threshold",
        type=int,
        default=DEFAULT_THRESHOLD,
        help="number of matches for a pattern to count",
    )

    args = parser.parse_args()

    candidate = open(args.candidate, encoding="utf-8").read()
    family = [open(p, encoding="utf-8").read() for p in args.family]
    report = score_overlap(
        candidate, family, depth=args.depth, threshold=args.match_threshold
    )
    print(format_overlap_report(report))


if __name__ == "__main__":
    _main()
