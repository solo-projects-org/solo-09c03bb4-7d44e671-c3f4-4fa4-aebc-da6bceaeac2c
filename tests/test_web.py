import importlib
import sys

import pytest

sys.path.insert(0, "/workspace")
from qc import store  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = str(tmp_path / "test.sqlite3")
    monkeypatch.setenv("QC_DB_PATH", db)
    store.DB_PATH = db
    store._schema_ready = False
    from qc import app as appmod

    appmod = importlib.reload(appmod)
    store._schema_ready = False
    store.init_db(db)
    appmod.app.config.update(TESTING=True, SECRET_KEY="test")
    with appmod.app.test_client() as c:
        yield c


def seed_via_web(c):
    """录入样例B：Y 支缺报，X 支全核上。"""
    assert c.post("/lists", data={
        "root": "ZG-P2000",
        "rows": ("ZG-P2000,ZG-P2000-X\nZG-P2000,ZG-P2000-Y\n"
                 "ZG-P2000-X,ZG-P2000-X1\nZG-P2000-X,ZG-P2000-X2\n"
                 "ZG-P2000-Y,ZG-P2000-Y1\nZG-P2000-Y,ZG-P2000-Y2"),
    }).status_code == 302
    for no, t, p in [("ZG-P2000", 100, 80), ("ZG-P2000-X", 60, 48),
                     ("ZG-P2000-Y", 40, 32), ("ZG-P2000-X1", 30, 24),
                     ("ZG-P2000-X2", 30, 24), ("ZG-P2000-Y1", 10, 8)]:
        r = c.post("/reports", data={"batch_no": no, "total": t, "pass_count": p})
        assert r.status_code == 302


def test_supply_page_partial_reconcile(client):
    seed_via_web(client)
    page = client.get("/supply/ZG-P2000").get_data(as_text=True)
    # X 支细分到最底，Y 支缺报停在拆分前一行
    for no in ("ZG-P2000-X1", "ZG-P2000-X2", "ZG-P2000-Y"):
        assert no in page
    assert "缺报子批：ZG-P2000-Y2" in page
    assert "拆分核不上" in page
    # 合计行：恒等于原批两项件数
    assert "100" in page and "80" in page


def test_csv_download_matches_and_uses_fresh_data(client):
    seed_via_web(client)
    body = client.get("/supply/ZG-P2000/csv").get_data(as_text=True)
    assert "供数批号" in body
    assert "ZG-P2000-Y,40,32" in body
    assert "缺报子批：ZG-P2000-Y2" in body
    assert "合计,100,80" in body
    # 补录 Y2 后，新下载按新档出数：Y 支继续细分
    client.post("/reports", data={"batch_no": "ZG-P2000-Y2", "total": 30, "pass_count": 24})
    body2 = client.get("/supply/ZG-P2000/csv").get_data(as_text=True)
    assert "ZG-P2000-Y1,10,8" in body2 and "ZG-P2000-Y2,30,24" in body2
    assert "缺报子批" not in body2
    # 删掉 Y1，Y 支又核不上
    client.post("/reports/ZG-P2000-Y1/delete")
    body3 = client.get("/supply/ZG-P2000/csv").get_data(as_text=True)
    assert "缺报子批：ZG-P2000-Y1" in body3


def test_pending_when_root_report_missing(client):
    client.post("/lists", data={"root": "ZG-P9", "rows": "ZG-P9,ZG-P9-A"})
    page = client.get("/supply/ZG-P9").get_data(as_text=True)
    assert "待补" in page
    assert "尚无现行质检报表" in page
    body = client.get("/supply/ZG-P9/csv").get_data(as_text=True)
    assert "待补" in body


def test_unregistered_root_with_report_supplies_itself(client):
    client.post("/reports", data={"batch_no": "ZG-SOLO", "total": 7, "pass_count": 5})
    page = client.get("/supply/ZG-SOLO").get_data(as_text=True)
    assert "未登记拆箱清单" in page
    assert "ZG-SOLO" in page and "无下级拆分" in page


def test_invalid_list_save_keeps_original(client):
    seed_via_web(client)
    before = client.get("/supply/ZG-P2000/csv").get_data(as_text=True)
    # 整份更换为非法清单（原批成了子批）
    r = client.post("/lists/ZG-P2000",
                    data={"rows": "ZG-P2000,ZG-P2000-X\nZG-P2000-X,ZG-P2000"})
    assert r.status_code == 400
    page = r.get_data(as_text=True)
    assert "沿用原清单" in page and "不能作为子批" in page
    # 原清单与供数结果不变
    assert client.get("/supply/ZG-P2000/csv").get_data(as_text=True) == before
    detail = client.get("/lists/ZG-P2000").get_data(as_text=True)
    assert "ZG-P2000-Y2" in detail          # 旧行还在
    assert "reject_list" in detail          # 留痕可见


def test_list_replace_whole_and_delete(client):
    seed_via_web(client)
    r = client.post("/lists/ZG-P2000", data={"rows": "ZG-P2000,ZG-P2000-X"})
    assert r.status_code == 302
    assert store.get_list("ZG-P2000") == [("ZG-P2000", "ZG-P2000-X")]
    # 新清单下只剩 X 一个子批：60≠100 → 拆分核不上，拆分前一行供数
    page = client.get("/supply/ZG-P2000").get_data(as_text=True)
    assert "拆分核不上" in page
    assert "总件数对不上：上级 100 ≠ 子批合计 60" in page
    r = client.post("/lists/ZG-P2000/delete")
    assert r.status_code == 302
    assert store.get_list("ZG-P2000") == []
    # 删清单后按未拆箱处理：原批自己供数
    page = client.get("/supply/ZG-P2000").get_data(as_text=True)
    assert "未登记拆箱清单" in page and "无下级拆分" in page


def test_report_validation_and_replace(client):
    r = client.post("/reports", data={"batch_no": "B1", "total": 10, "pass_count": 11},
                    follow_redirects=True)
    assert "全过件数不能大于总件数" in r.get_data(as_text=True)
    assert store.list_reports() == []
    client.post("/reports", data={"batch_no": "B1", "total": 10, "pass_count": 4})
    client.post("/reports", data={"batch_no": "B1", "total": 12, "pass_count": 6})
    reps = store.list_reports()
    assert len(reps) == 1 and reps[0]["total"] == 12 and reps[0]["pass_count"] == 6


def test_samples_load_and_query(client):
    assert client.post("/samples/tree_ok.json").status_code == 302
    page = client.get("/supply/ZG-P1000").get_data(as_text=True)
    for no in ("ZG-P1000-A1", "ZG-P1000-A2", "ZG-P1000-B"):
        assert no in page
    assert "拆分核不上" not in page

    assert client.post("/samples/tree_partial.json").status_code == 302
    page = client.get("/supply/ZG-P2000").get_data(as_text=True)
    assert "缺报子批：ZG-P2000-Y2" in page

    assert client.post("/samples/tree_mismatch.json").status_code == 302
    page = client.get("/supply/ZG-P3000").get_data(as_text=True)
    assert "总件数对不上：上级 100 ≠ 子批合计 95" in page
    # 全过件数核上了，不应出现
    assert "全过件数对不上" not in page


def test_index_lists_and_health(client):
    seed_via_web(client)
    page = client.get("/").get_data(as_text=True)
    assert "ZG-P2000" in page
    assert client.get("/healthz").get_json() == {"ok": True}
    audit = client.get("/audit").get_data(as_text=True)
    assert "save_list" in audit and "save_report" in audit
