"""Defect-attribution engine for legacy quality-control reports.

Model
-----
A batch of pieces is described by one shared vector of defect-combination
counts ``x[m]``: ``x[m]`` is the number of pieces that exhibit exactly the
set of defects encoded by bitmask ``m`` (``m == 0`` means all-pass pieces).

A legacy report ``r`` carries

* its own attribution ``order`` (a permutation of the ``n`` defect types),
* ``counts[i]`` -- the number of pieces attributed to type ``i`` (first cause),
* ``pass_count`` -- all-pass pieces.

Under an order, a piece with defect mask ``m`` is attributed only to the
earliest type of ``m`` in that order.  Hence report ``r`` is reproducible
exactly when, for every type ``i``,

    counts[i] = sum(x[m] for m whose earliest type under order is i)

and ``x[0] == pass_count``.  All reports of a batch must be reproduced by
one and the same non-negative integer ``x``.

The unified ("new") table is ``new_counts[i] = sum(x[m] whose earliest type
under the new order is i)``.  A CSV may be issued only when *every* integer
``x`` compatible with the archive yields the same ``new_counts``.

We decide that with an integer program (HiGHS through SciPy): optimise
``new_counts[i]`` to its minimum and maximum over the feasible integer set.
If the optimum is identical for every type, the new table is forced.  If a
range is non-degenerate, the two optimal witnesses are exactly two different
new tables together with distributions that reproduce the archive.

``x[m]`` is bounded by the batch size: the equations above plus
``x[0] = pass`` imply ``sum(x) = pass + sum(counts)``, so no valid solution
is cut off by the bound.  The bound is enforced in the ILP; the optimizer's
answer is then re-checked with exact Python integer arithmetic, because
floating-point LP solutions must never be trusted with a CSV decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

MAX_TYPES = 6
MAX_COUNT = 10_000_000


# --------------------------------------------------------------------------
# basic helpers
# -------------------------------------------------------------------------

def validate_order(order: Sequence[int], n: int) -> tuple[int, ...]:
    order = tuple(int(x) for x in order)
    if len(order) != n or set(order) != set(range(n)):
        raise ValueError("归因顺序必须是全部缺陷类别的一个排列")
    return order


def validate_counts(counts: Sequence[int], n: int) -> tuple[int, ...]:
    counts = tuple(int(x) for x in counts)
    if len(counts) != n:
        raise ValueError("首因件数个数与缺陷类别数不符")
    for c in counts:
        if c < 0:
            raise ValueError("首因件数不能为负数")
        if c > MAX_COUNT:
            raise ValueError(f"首因件数超过上限 {MAX_COUNT}")
    return counts


def mask_bits(m: int) -> list[int]:
    return [i for i in range(MAX_TYPES) if m & (1 << i)]


def mask_to_names(m: int, names: Sequence[str]) -> str:
    if m == 0:
        return "全过（无缺陷）"
    return " + ".join(names[i] for i in mask_bits(m) if i < len(names))


def first_of_mask(m: int, order: Sequence[int]) -> int | None:
    """Earliest type of mask ``m`` under ``order`` (None for mask 0)."""
    if m == 0:
        return None
    rank = {t: r for r, t in enumerate(order)}
    return min((b for b in mask_bits(m)), key=lambda b: rank[b])


# --------------------------------------------------------------------------
# specifications
# -------------------------------------------------------------------------

@dataclass(frozen=True)
class ReportSpec:
    report_no: str
    order: tuple[int, ...]
    counts: tuple[int, ...]
    pass_count: int

    def total(self) -> int:
        return self.pass_count + sum(self.counts)


@dataclass
class Analysis:
    status: str                       # empty | conflict | unique | ambiguous
    message: str = ""
    new_counts: list[int] | None = None      # unique case
    pass_count: int | None = None
    compatible: list[int] | None = None      # one compatible x (all cases with a solution)
    tables: list[list[int]] = field(default_factory=list)
    witnesses: list[list[int]] = field(default_factory=list)
    varying: list[int] = field(default_factory=list)
    conflict_reports: list[str] = field(default_factory=list)
    combos: list[list[dict]] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "message": self.message,
            "new_counts": self.new_counts,
            "pass_count": self.pass_count,
            "compatible": self.compatible,
            "tables": self.tables,
            "witnesses": self.witnesses,
            "varying": self.varying,
            "conflict_reports": self.conflict_reports,
            "combos": self.combos,
        }


# --------------------------------------------------------------------------
# integer model
# --------------------------------------------------------------------------

def _masks(n: int) -> list[int]:
    return list(range(1 << n))


def _group_rows(n: int, order: Sequence[int]) -> list[list[int]]:
    """Rows (one per type) with 1 for every mask whose first cause is that type."""
    masks = _masks(n)
    rows = [[0] * len(masks) for _ in range(n)]
    for j, m in enumerate(masks):
        t = first_of_mask(m, order)
        if t is not None:
            rows[t][j] = 1
    return rows


def _build_matrices(n: int, reports: Sequence[ReportSpec]):
    masks = _masks(n)
    nv = len(masks)
    rows = []
    lbs = []
    ubs = []
    # x[0] must equal every report's all-pass count: all reports share one
    # batch, so the shared combination vector has a single all-pass entry.
    for r in reports:
        row = [0] * nv
        row[0] = 1
        rows.append(row)
        lbs.append(r.pass_count)
        ubs.append(r.pass_count)
        # a report whose "first cause" order omits types cannot be interpreted
        if len(r.order) != n:
            raise ValueError("报表的归因顺序缺少类别")
        gr = _group_rows(n, r.order)
        for i in range(n):
            rows.append(gr[i])
            lbs.append(r.counts[i])
            ubs.append(r.counts[i])
        # no pieces are unaccounted for: total = pass + sum(first causes)
        row = [1] * nv
        row[0] = 0
        rows.append(row)
        lbs.append(sum(r.counts))
        ubs.append(sum(r.counts))
    A = np.array(rows, dtype=float)
    total = max((r.total() for r in reports), default=0)
    upper = np.full(nv, float(max(total, 0)))
    return masks, A, np.array(lbs, dtype=float), np.array(ubs, dtype=float), upper


def _solve(n: int, reports: Sequence[ReportSpec], c: np.ndarray, extra=None):
    masks, A, lbs, ubs, upper = _build_matrices(n, reports)
    if extra is not None:
        A = np.vstack([A, extra[0]])
        lbs = np.concatenate([lbs, extra[1]])
        ubs = np.concatenate([ubs, extra[2]])
    res = milp(
        c=np.asarray(c, dtype=float),
        constraints=LinearConstraint(A, lbs, ubs),
        integrality=np.ones(len(masks)),
        bounds=Bounds(np.zeros(len(masks)), upper),
        options={"presolve": True},
    )
    return res


def _solution_vector(res, n: int) -> list[int] | None:
    if res.x is None:
        return None
    return [int(round(v)) for v in res.x]


def _verify(n: int, reports: Sequence[ReportSpec], x: Sequence[int]) -> bool:
    """Exact integer verification of the model constraints."""
    if len(x) != (1 << n) or any(v < 0 for v in x):
        return False
    if not reports:
        return True
    masks = _masks(n)
    for r in reports:
        if x[0] != r.pass_count:
            return False
        for i in range(n):
            s = 0
            for j, m in enumerate(masks):
                if first_of_mask(m, r.order) == i:
                    s += x[j]
            if s != r.counts[i]:
                return False
        if sum(x[1:]) != sum(r.counts):
            return False
    return True


def feasible(n: int, reports: Sequence[ReportSpec]) -> bool:
    if not reports:
        return True
    res = _solve(n, reports, np.zeros(1 << n))
    if res.status == 2:
        return False
    return res.status == 0 and _solution_vector(res, n) is not None


def minimal_conflict(n: int, reports: list[ReportSpec]) -> list[str]:
    """Shrink an infeasible set to one where every proper subset is feasible."""
    subset = list(reports)
    if feasible(n, subset):
        return []
    if len(subset) == 1:
        return [subset[0].report_no]
    changed = True
    while changed:
        changed = False
        for idx in range(len(subset)):
            trial = subset[:idx] + subset[idx + 1:]
            if not feasible(n, trial):  # an empty set is trivially feasible
                subset = trial
                changed = True
                break
    return [r.report_no for r in subset]


# --------------------------------------------------------------------------
# analysis
# --------------------------------------------------------------------------

def _counts_from_x(n: int, order: Sequence[int], x: Sequence[int]) -> list[int]:
    out = [0] * n
    for m, v in enumerate(x):
        t = first_of_mask(m, order)
        if t is not None:
            out[t] += v
    return out


def _evidence_combos(n: int, names: Sequence[str], x: Sequence[int]) -> list[dict]:
    out = []
    for m, v in enumerate(x):
        if v:
            out.append({"mask": m, "label": mask_to_names(m, names), "count": int(v)})
    return out


def analyze(
    n: int,
    reports: Sequence[ReportSpec],
    new_order: Sequence[int],
    names: Sequence[str],
) -> Analysis:
    new_order = validate_order(new_order, n)
    names = list(names)
    if not reports:
        return Analysis(status="empty", message="尚未录入任何报表")

    # common all-pass count (each report's own field must agree)
    passes = {r.pass_count for r in reports}
    if len(passes) > 1:
        bad = sorted({r.report_no for r in reports if r.pass_count != reports[0].pass_count})
        return Analysis(
            status="conflict",
            message="同一批次各报表的全过件数不一致。",
            conflict_reports=sorted({reports[0].report_no, *bad}),
        )

    if not feasible(n, reports):
        return Analysis(
            status="conflict",
            message="现有报表无法由同一份缺陷组合件数复算，已退回。",
            conflict_reports=minimal_conflict(n, list(reports)),
        )

    base_res = _solve(n, reports, np.zeros(1 << n))
    if base_res.status != 0 or base_res.x is None:
        return Analysis(status="conflict", message="求解失败，未改动原档。")
    base = _solution_vector(base_res, n)
    if not _verify(n, reports, base):
        return Analysis(status="conflict", message="内部校验失败，未改动原档。")
    base_table = _counts_from_x(n, new_order, base)

    masks = _masks(n)
    varying: list[int] = []
    ranges: dict[int, tuple[list[int], list[int]]] = {}
    for t in range(n):
        c = np.array([1.0 if first_of_mask(m, new_order) == t else 0.0 for m in masks])
        lo_res = _solve(n, reports, c)
        hi_res = _solve(n, reports, -c)
        if lo_res.status != 0 or hi_res.status != 0:
            return Analysis(status="conflict", message="求解失败，未改动原档。")
        lo_x = _solution_vector(lo_res, n)
        hi_x = _solution_vector(hi_res, n)
        if not (_verify(n, reports, lo_x) and _verify(n, reports, hi_x)):
            return Analysis(
                status="conflict",
                message="求解结果未通过整数复算校验，已按保守策略不提供 CSV；请核对录入后重试。",
            )
        lo_val = _counts_from_x(n, new_order, lo_x)[t]
        hi_val = _counts_from_x(n, new_order, hi_x)[t]
        if lo_val != hi_val:
            varying.append(t)
            ranges[t] = (lo_x, hi_x)

    if not varying:
        return Analysis(
            status="unique",
            message="所有相容的缺陷组合分布都得到同一张新表，可提供 CSV。",
            new_counts=base_table,
            pass_count=reports[0].pass_count,
            compatible=base,
            combos=[_evidence_combos(n, names, base)],
        )

    # choose the type with the widest spread, then verify the two witnesses
    # are genuinely different tables.
    chosen = max(
        varying,
        key=lambda t: abs(
            _counts_from_x(n, new_order, ranges[t][1])[t]
            - _counts_from_x(n, new_order, ranges[t][0])[t]
        ),
    )
    w_lo, w_hi = ranges[chosen]
    t_lo = _counts_from_x(n, new_order, w_lo)
    t_hi = _counts_from_x(n, new_order, w_hi)
    if not (_verify(n, reports, w_lo) and _verify(n, reports, w_hi)):
        return Analysis(status="conflict", message="内部校验失败，未改动原档。")
    if t_lo == t_hi:
        return Analysis(status="conflict", message="无法构造两张不同的新表，未改动原档。")

    order = sorted(range(n), key=lambda t: (-abs(t_lo[t] - t_hi[t]), t))
    return Analysis(
        status="ambiguous",
        message="存在多种相容的组合分布，且它们得到不同的新表；不提供 CSV，请查证。",
        pass_count=reports[0].pass_count,
        compatible=base,
        tables=[t_lo, t_hi],
        witnesses=[w_lo, w_hi],
        varying=order,
        combos=[
            _evidence_combos(n, names, w_lo),
            _evidence_combos(n, names, w_hi),
        ],
    )


# --------------------------------------------------------------------------
# brute-force reference implementation (tests only, tiny instances)
# --------------------------------------------------------------------------

def brute_force_solutions(
    n: int,
    reports: Sequence[ReportSpec],
    limit: int = 200_000,
) -> list[list[int]]:
    """Enumerate every non-negative integer x reproducing the reports.

    Only usable for tiny totals; raises RuntimeError if the search space is
    too large.
    """
    if not reports:
        return []
    total = reports[0].total()
    if any(r.pass_count != reports[0].pass_count for r in reports):
        return []
    pass_count = reports[0].pass_count
    masks = _masks(n)
    out = []

    # columns = non-pass masks, grouped by first cause under report R1
    rows = []
    for r in reports:
        gr = _group_rows(n, r.order)
        for i in range(n):
            rows.append(([j for j in range(1, len(masks)) if gr[i][j]], r.counts[i]))

    col_order = sorted(range(1, len(masks)), key=lambda j: min(
        (rank for rank, t in enumerate(reports[0].order) if masks[j] & (1 << t)), default=0))
    pos = {j: k for k, j in enumerate(col_order)}
    row_cols = [[pos[j] for j in cols if j in pos] for cols, _ in rows]

    x = [0] * len(masks)
    x[0] = pass_count
    remaining = [rhs for _, rhs in rows]
    found = 0

    def rec(k: int):
        nonlocal found
        if k == len(col_order):
            if all(v == 0 for v in remaining):
                out.append(x[:])
                found += 1
                if found > limit:
                    raise RuntimeError("too many solutions")
            return
        col = col_order[k]
        cap = total - pass_count
        for ri, cols in enumerate(row_cols):
            if pos[col] in cols:
                cap = min(cap, remaining[ri])
        if cap < 0:
            return
        for v in range(cap + 1):
            for ri, cols in enumerate(row_cols):
                if pos[col] in cols:
                    remaining[ri] -= v
            x[col] = v
            rec(k + 1)
            for ri, cols in enumerate(row_cols):
                if pos[col] in cols:
                    remaining[ri] += v
        x[col] = 0

    rec(0)
    return out
