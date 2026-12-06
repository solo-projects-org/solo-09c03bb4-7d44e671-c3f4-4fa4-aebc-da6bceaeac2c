import itertools
import random
import sys

sys.path.insert(0, "/workspace")
from qc import engine as E


def counts_new(n, order, x):
    return tuple(E._counts_from_x(n, order, x))


def test_matrix_and_recompute_agree():
    n = 3
    order = (2, 0, 1)
    masks, A = E._group_rows(n, order), None
    for x in itertools.product(range(3), repeat=8):
        assert counts_new(n, order, x) == tuple(E._counts_from_x(n, order, x))


def test_exhaustive_two_type_matches_brute_force():
    n = 2
    for p in range(1, 5):
        for a, b, c, d in itertools.product(range(5), repeat=4):
            reps = [
                E.ReportSpec("R1", (0, 1), (a, b), p),
                E.ReportSpec("R2", (1, 0), (c, d), p),
            ]
            sols = E.brute_force_solutions(n, reps)
            if not sols:
                assert not E.feasible(n, reps)
                assert E.analyze(n, reps, (0, 1), ["A", "B"]).status == "conflict"
                continue
            recomputed = {
                (r.order, tuple(E._counts_from_x(n, r.order, x))): True
                for x in sols
                for r in reps
                if tuple(E._counts_from_x(n, r.order, x)) != r.counts
            }
            assert not recomputed
            a_res = E.analyze(n, reps, (0, 1), ["A", "B"])
            assert a_res.status in ("unique", "ambiguous")
            if a_res.status == "unique":
                assert a_res.new_counts is not None


def test_confidence_rule_agrees_with_brute_force_three_types():
    n = 3
    random.seed(1234)
    orders = list(itertools.permutations(range(n)))
    for _ in range(40):
        x = [random.randint(0, 2) for _ in range(8)]
        x[0] = random.randint(1, 4)
        chosen = random.sample(orders, 2)
        reps = [
            E.ReportSpec(f"R{k+1}", o, tuple(E._counts_from_x(n, o, x)), x[0])
            for k, o in enumerate(chosen)
        ]
        sols = E.brute_force_solutions(n, reps)
        assert sols
        for new_order in orders:
            tabs = {tuple(E._counts_from_x(n, new_order, s)) for s in sols}
            res = E.analyze(n, reps, new_order, ["A", "B", "C"])
            assert res.status in ("unique", "ambiguous")
            if len(tabs) == 1:
                assert res.status == "unique" and tuple(res.new_counts) == next(iter(tabs))
            else:
                assert res.status == "ambiguous"
                assert tuple(res.tables[0]) in tabs and tuple(res.tables[1]) in tabs
                assert res.tables[0] != res.tables[1]
                for w, t in zip(res.witnesses, res.tables):
                    assert E._verify(n, reps, w)
                    assert tuple(E._counts_from_x(n, new_order, w)) == tuple(t)


def test_single_report_new_order_is_either_identical_or_ambiguous():
    n = 3
    x = [5, 2, 0, 1, 0, 3, 4, 2]
    reps = [E.ReportSpec("R1", (0, 1, 2), tuple(E._counts_from_x(n, (0, 1, 2), x)), 5)]
    same = E.analyze(n, reps, (0, 1, 2), ["A", "B", "C"])
    assert same.status == "unique" and list(same.new_counts) == list(reps[0].counts)
    other = E.analyze(n, reps, (2, 1, 0), ["A", "B", "C"])
    assert other.status == "ambiguous"
    assert other.tables[0] != other.tables[1]


def test_batch_size_and_pass_mismatch_is_conflict():
    n = 2
    reps = [E.ReportSpec("R1", (0, 1), (1, 2), 3), E.ReportSpec("R2", (1, 0), (2, 1), 4)]
    res = E.analyze(n, reps, (0, 1), ["A", "B"])
    assert res.status == "conflict"
    assert set(res.conflict_reports) == {"R1", "R2"}


def test_impossible_counts_are_conflict_and_minimal():
    n = 3
    good = [E.ReportSpec("R1", (0, 1, 2), (4, 3, 2), 5)]
    bad = E.ReportSpec("R9", (1, 2, 0), (0, 9, 0), 5)
    a = E.analyze(n, good, (2, 1, 0), ["A", "B", "C"])
    assert a.status == "ambiguous"
    c = E.analyze(n, good + [bad], (0, 1, 2), ["A", "B", "C"])
    assert c.status == "conflict"
    assert "R9" in c.conflict_reports


def test_conflicting_reports_are_pruned_to_irreducible_pair():
    n = 3
    reps = [
        E.ReportSpec("R1", (0, 1, 2), (3, 2, 1), 4),
        E.ReportSpec("R2", (2, 0, 1), (2, 2, 2), 4),
        E.ReportSpec("R3", (1, 2, 0), (2, 3, 1), 4),
        E.ReportSpec("R4", (2, 1, 0), (1, 4, 1), 4),
    ]
    res = E.analyze(n, reps, (0, 1, 2), ["A", "B", "C"])
    assert res.status == "conflict"
    assert len(res.conflict_reports) >= 2
    subset = [r for r in reps if r.report_no in res.conflict_reports]
    assert not E.feasible(n, subset)
    for r in subset:
        rest = [s for s in subset if s.report_no != r.report_no]
        assert E.feasible(n, rest)


def test_all_zero_batch_is_unique():
    n = 2
    reps = [E.ReportSpec("Z", (0, 1), (0, 0), 0)]
    res = E.analyze(n, reps, (0, 1), ["A", "B"])
    assert res.status == "unique"
    assert res.new_counts == [0, 0]
    assert res.pass_count == 0


def test_reports_must_share_total_and_pass():
    n = 2
    x = [5, 3, 4, 2]
    good = E.ReportSpec("R1", (0, 1), tuple(E._counts_from_x(n, (0, 1), x)), 5)
    other_total = E.ReportSpec("R2", (1, 0), (0, 0), 5)  # 5 pieces, not 14
    assert E.feasible(n, [good])
    assert not E.feasible(n, [good, other_total])


def test_scale_is_fast():
    n = 6
    x = [10] * 64
    x[0] = 50
    order = tuple(range(6))
    reps = [E.ReportSpec("R1", order, tuple(E._counts_from_x(n, order, x)), x[0])]
    res = E.analyze(n, reps, order, [f"T{i}" for i in range(6)])
    assert res.status == "unique"
    assert list(res.new_counts) == list(reps[0].counts)
