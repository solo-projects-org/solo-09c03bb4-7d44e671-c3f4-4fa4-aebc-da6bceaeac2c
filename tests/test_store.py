import sys
import threading

import pytest

sys.path.insert(0, "/workspace")
from qc import store  # noqa: E402


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "t.sqlite3")
    store.init_db(path)
    return path


def seed_ok(db):
    store.save_report("R", 100, 60, path=db)
    store.save_report("A", 60, 36, path=db)
    store.save_report("B", 40, 24, path=db)
    store.save_list("R", [("R", "A"), ("R", "B")], path=db)


# --------------------------------------------------------------------------
# 回退：保存失败沿用原清单
# --------------------------------------------------------------------------

def test_failed_list_save_keeps_original(db):
    seed_ok(db)
    bad = store.save_list("R", [("R", "A"), ("A", "R")], path=db)   # 原批成了子批
    assert not bad["saved"] and "不能作为子批" in bad["error"]
    assert store.get_list("R", path=db) == [("R", "A"), ("R", "B")]
    # 供数结果也不变
    res = store.fetch_supply("R", path=db)
    assert [r.batch_no for r in res["rows"]] == ["A", "B"]
    # 留痕里有拒绝记录
    assert any(a["action"] == "reject_list" for a in store.audit_log(path=db))


def test_list_replace_is_whole(db):
    seed_ok(db)
    ok = store.save_list("R", [("R", "C")], path=db)
    assert ok["saved"] and ok["rows"] == 1
    assert store.get_list("R", path=db) == [("R", "C")]
    meta = store.list_meta("R", path=db)
    assert meta is not None and meta["created_at"] <= meta["updated_at"]


def test_delete_list_cascades(db):
    seed_ok(db)
    assert store.delete_list("R", path=db)
    assert store.get_list("R", path=db) == []
    assert store.list_meta("R", path=db) is None
    assert not store.delete_list("R", path=db)      # 再删返回 False


# --------------------------------------------------------------------------
# 快照：取数期间可换报，本次取数不受干扰；新查询按新档出数
# --------------------------------------------------------------------------

def test_read_snapshot_stable_while_report_replaced(db):
    seed_ok(db)
    conn = store._connect(db)
    try:
        conn.execute("BEGIN")
        rows1, reps1, _ = store.read_snapshot(conn, "R")
        # 另一连接换报：B 改成 41/24，拆分不再核上
        store.save_report("B", 41, 24, path=db)
        rows2, reps2, _ = store.read_snapshot(conn, "R")
        conn.commit()
    finally:
        conn.close()
    # 取数期间（同一读事务内）快照不变
    assert rows1 == rows2 == [("R", "A"), ("R", "B")]
    assert reps1 == reps2 and reps1["B"] == (40, 24)
    # 换报生效后，新查询按新档出数：B 对不上 → 拆分前一行 R 供数
    res = store.fetch_supply("R", path=db)
    assert [r.batch_no for r in res["rows"]] == ["R"]
    assert res["rows"][0].mismatches == [
        {"item": "总件数", "parent": 100, "children": 101}]


def test_new_query_sees_committed_report_and_delete(db):
    seed_ok(db)
    assert [r.batch_no for r in store.fetch_supply("R", path=db)["rows"]] == ["A", "B"]
    store.delete_report("B", path=db)               # 删档生效
    res = store.fetch_supply("R", path=db)
    assert [r.batch_no for r in res["rows"]] == ["R"]
    assert res["rows"][0].missing == ["B"]
    store.save_report("B", 40, 24, path=db)         # 补报生效
    assert [r.batch_no for r in store.fetch_supply("R", path=db)["rows"]] == ["A", "B"]


def test_pending_root(db):
    res = store.fetch_supply("NOPE", path=db)
    assert res["status"] == "pending" and res["rows"] == []
    assert res["has_list"] is False


# --------------------------------------------------------------------------
# 并发：多线程同时换报/换清单/取数，不出错且结果始终自洽
# --------------------------------------------------------------------------

def test_concurrent_writes_and_reads(db):
    seed_ok(db)
    errors = []

    def writer_reports():
        try:
            for _ in range(15):
                store.save_report("B", 40, 24, path=db)
                store.save_report("A", 60, 36, path=db)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def writer_lists():
        try:
            for _ in range(15):
                store.save_list("R", [("R", "A"), ("R", "B")], path=db)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader():
        try:
            for _ in range(40):
                res = store.fetch_supply("R", path=db)
                assert res["status"] == "ok"
                # 不变量：供数合计恒等于原批两项件数
                assert res["total"] == 100 and res["pass_count"] == 60
                assert {r.batch_no for r in res["rows"]} in ({"A", "B"}, {"R"})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = ([threading.Thread(target=writer_reports) for _ in range(2)]
               + [threading.Thread(target=writer_lists) for _ in range(2)]
               + [threading.Thread(target=reader) for _ in range(3)])
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    res = store.fetch_supply("R", path=db)
    assert [r.batch_no for r in res["rows"]] == ["A", "B"]


def test_concurrent_list_replacement_stays_valid(db):
    """两个线程同时整份换清单：最终落库的一定是其中一份完整合法的树。"""
    store.save_list("R", [("R", "A")], path=db)
    errors = []

    def repl(rows):
        try:
            for _ in range(10):
                store.save_list("R", rows, path=db)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=repl, args=([("R", "A"), ("R", "B")],))
    t2 = threading.Thread(target=repl, args=([("R", "C"), ("C", "D")],))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert not errors
    final = store.get_list("R", path=db)
    assert final in ([("R", "A"), ("R", "B")], [("R", "C"), ("C", "D")])


# --------------------------------------------------------------------------
# 导入
# --------------------------------------------------------------------------

def test_import_bundle_atomic(db):
    bad = {"root": "R", "rows": [["R", "A"], ["A", "R"]],
           "reports": [{"batch_no": "R", "total": 1, "pass_count": 1}]}
    with pytest.raises(ValueError):
        store.import_bundle(bad, path=db)
    assert store.list_lists(path=db) == [] and store.list_reports(path=db) == []

    good = {"root": "R", "rows": [["R", "A"]],
            "reports": [{"batch_no": "R", "total": 5, "pass_count": 3},
                        {"batch_no": "A", "total": 5, "pass_count": 3}]}
    assert store.import_bundle(good, path=db) == "R"
    assert [r.batch_no for r in store.fetch_supply("R", path=db)["rows"]] == ["A"]
