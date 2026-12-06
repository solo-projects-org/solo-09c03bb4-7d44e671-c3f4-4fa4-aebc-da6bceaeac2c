import sys

import pytest

sys.path.insert(0, "/workspace")
from qc import engine  # noqa: E402


# --------------------------------------------------------------------------
# 清单校验
# --------------------------------------------------------------------------

def test_validate_list_ok_and_normalize():
    root, rows = engine.validate_list(
        " R ",
        [("R", "A"), ("R", "B"), ("A", "A1")],
    )
    assert root == "R"
    assert rows == [("R", "A"), ("R", "B"), ("A", "A1")]


def test_validate_list_empty_is_unpacked():
    root, rows = engine.validate_list("R", [])
    assert (root, rows) == ("R", [])


@pytest.mark.parametrize("rows,needle", [
    ([("R", "R")], "上级与子批相同"),
    ([("A", "R")], "不能作为子批"),
    ([("R", "A"), ("R", "A")], "出现多次"),
    ([("R", "A"), ("B", "A")], "出现多次"),          # 两个上级抢一个子批
    ([("A", "B"), ("B", "A")], "没有从原批"),          # 环
    ([("R", "A"), ("C", "D")], "没有从原批"),          # 挂不上的行
    ([("R", "A"), ("A", "B"), ("B", "A")], "出现多次"),  # 环 + 重复子批
])
def test_validate_list_rejects(rows, needle):
    with pytest.raises(ValueError) as exc:
        engine.validate_list("R", rows)
    assert needle in str(exc.value)


def test_validate_list_rejects_bad_batch_no():
    with pytest.raises(ValueError):
        engine.validate_list("", [("R", "A")])
    with pytest.raises(ValueError):
        engine.validate_list("R", [("R", "A,B")])     # 逗号不允许
    with pytest.raises(ValueError):
        engine.validate_list("R", [("R", "A B")])     # 空白不允许
    with pytest.raises(ValueError):
        engine.validate_list("R", [("R", "A/B")])     # 斜杠不允许
    with pytest.raises(ValueError):
        engine.validate_list("R", [("R", "x" * 65)])  # 超长


def test_validate_list_row_shape():
    with pytest.raises(ValueError) as exc:
        engine.validate_list("R", [("R", "A", "B")])
    assert "两个值" in str(exc.value)


def test_validate_report():
    assert engine.validate_report("10", "4") == (10, 4)
    with pytest.raises(ValueError):
        engine.validate_report(10, 11)                # 全过 > 总件数
    with pytest.raises(ValueError):
        engine.validate_report(-1, 0)
    with pytest.raises(ValueError):
        engine.validate_report("abc", 0)


# --------------------------------------------------------------------------
# 供数计算
# --------------------------------------------------------------------------

def reps(**kw):
    return {k: tuple(v) for k, v in kw.items()}


def test_pending_when_root_has_no_report():
    res = engine.supply_rows("R", [("R", "A")], reps(A=(10, 5)))
    assert res["status"] == "pending"
    assert res["rows"] == []


def test_leaf_root_supplies_itself():
    res = engine.supply_rows("R", [], reps(R=(10, 6)))
    assert res["status"] == "ok"
    assert [(r.batch_no, r.total, r.pass_count, r.stop) for r in res["rows"]] == \
        [("R", 10, 6, "leaf")]
    assert res["total"] == 10 and res["pass_count"] == 6


def test_full_reconcile_goes_deepest():
    rows = [("R", "A"), ("R", "B"), ("A", "A1"), ("A", "A2")]
    res = engine.supply_rows("R", rows, reps(
        R=(100, 60), A=(60, 36), B=(40, 24), A1=(30, 18), A2=(30, 18)))
    assert [r.batch_no for r in res["rows"]] == ["A1", "A2", "B"]
    assert res["total"] == 100 and res["pass_count"] == 60


def test_missing_child_stops_at_parent_and_lists_it():
    rows = [("R", "A"), ("R", "B")]
    res = engine.supply_rows("R", rows, reps(R=(100, 60), A=(60, 36)))
    assert len(res["rows"]) == 1
    row = res["rows"][0]
    assert row.batch_no == "R" and row.stop == "unreconciled"
    assert row.missing == ["B"]
    assert row.mismatches == []


def test_mismatch_items_are_listed():
    rows = [("R", "A"), ("R", "B")]
    # 总件数、全过件数都对不上
    res = engine.supply_rows("R", rows, reps(R=(100, 60), A=(60, 36), B=(41, 25)))
    row = res["rows"][0]
    assert row.batch_no == "R" and row.stop == "unreconciled"
    assert row.missing == []
    assert row.mismatches == [
        {"item": "总件数", "parent": 100, "children": 101},
        {"item": "全过件数", "parent": 60, "children": 61},
    ]
    # 只有全过件数对不上
    res2 = engine.supply_rows("R", rows, reps(R=(100, 60), A=(60, 36), B=(40, 25)))
    assert res2["rows"][0].mismatches == [
        {"item": "全过件数", "parent": 60, "children": 61}]


def test_failed_branch_stops_others_continue():
    """Y 支缺报停住，X 支照常细分到最底。"""
    rows = [("R", "X"), ("R", "Y"),
            ("X", "X1"), ("X", "X2"),
            ("Y", "Y1"), ("Y", "Y2")]
    res = engine.supply_rows("R", rows, reps(
        R=(100, 80), X=(60, 48), Y=(40, 32),
        X1=(30, 24), X2=(30, 24), Y1=(10, 8)))
    got = {r.batch_no: r for r in res["rows"]}
    assert list(got) == ["X1", "X2", "Y"]
    assert got["Y"].missing == ["Y2"]
    assert got["X1"].stop == "leaf"
    assert res["total"] == 100 and res["pass_count"] == 80


def test_deep_mismatch_does_not_block_sibling_subtree():
    rows = [("R", "A"), ("R", "B"),
            ("A", "A1"), ("A", "A2"),
            ("B", "B1"), ("B", "B2")]
    res = engine.supply_rows("R", rows, reps(
        R=(100, 50), A=(60, 30), B=(40, 20),
        A1=(60, 30), A2=(0, 0),          # A 支核上（60+0=60）
        B1=(10, 5), B2=(20, 10)))        # B 支：10+20≠40 → B 供数
    got = {r.batch_no: r for r in res["rows"]}
    assert list(got) == ["A1", "A2", "B"]
    assert got["B"].mismatches == [
        {"item": "总件数", "parent": 40, "children": 30},
        {"item": "全过件数", "parent": 20, "children": 15},
    ]
    assert res["total"] == 100 and res["pass_count"] == 50


def test_supply_rows_always_sum_to_root():
    """不变量：无论哪里停，供数行合计恒等于原批两项件数。"""
    rows = [("R", "A"), ("R", "B"), ("A", "A1"), ("A", "A2"), ("B", "B1")]
    base = dict(R=(100, 60), A=(60, 36), B=(40, 24),
                A1=(30, 18), A2=(30, 18), B1=(40, 24))
    variants = [
        base,
        {k: v for k, v in base.items() if k != "A1"},      # 缺 A1
        {k: v for k, v in base.items() if k != "B"},       # 缺 B
        dict(base, B=(41, 24)),                            # B 对不上
        dict(base, A1=(31, 18)),                           # A1 对不上
        dict(base, A=(60, 35)),                            # A 全过对不上
    ]
    for v in variants:
        res = engine.supply_rows("R", rows, v)
        assert res["status"] == "ok"
        assert res["total"] == 100 and res["pass_count"] == 60
