import importlib
import json
import os
import sys
import tempfile

import pytest

sys.path.insert(0, "/workspace")
from qc import engine, store  # noqa: E402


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
        yield c, appmod


names = ["冲压裂纹", "尺寸超差", "表面划伤", "焊缝气孔"]
unique_reports = [
    {"report_no": "R-0711", "order": [3, 1, 2, 0], "counts": [3, 3, 2, 15], "pass_count": 5},
    {"report_no": "R-0712", "order": [1, 0, 2, 3], "counts": [10, 9, 2, 2], "pass_count": 5},
]
ambiguous_reports = [
    {"report_no": "R-0801", "order": [1, 3, 2, 0], "counts": [0, 5, 1, 2], "pass_count": 2},
    {"report_no": "R-0802", "order": [2, 1, 0, 3], "counts": [0, 3, 5, 0], "pass_count": 2},
]


def load(c, appmod, payload):
    return c.post("/import", data={"payload": json.dumps(payload, ensure_ascii=False)})


def test_import_unique_then_csv(client):
    c, appmod = client
    r = load(c, appmod, {"name": "A", "type_names": names, "new_order": [1, 3, 2, 0],
                         "reports": unique_reports})
    assert r.status_code == 302
    page = c.get("/batches/1").get_data(as_text=True)
    assert "可唯一复算" in page
    # CSV requires the token shown on the page
    analysis = store.analyze_batch(1)
    token = appmod.csv_token(analysis)
    csv_res = c.get(f"/batches/1/csv?token={token}")
    assert csv_res.status_code == 200
    text = csv_res.get_data(as_text=True)
    assert "冲压裂纹,3" in text and "全过件数,5" in text
    assert csv_res.headers["Content-Disposition"].endswith("batch_1_unified.csv\"")


def test_csv_refused_when_token_missing_or_ambiguous(client):
    c, appmod = client
    load(c, appmod, {"name": "A", "type_names": names, "new_order": [1, 3, 2, 0],
                     "reports": unique_reports})
    assert c.get("/batches/1/csv").status_code == 409

    load(c, appmod, {"name": "B", "type_names": names, "new_order": [0, 1, 2, 3],
                     "reports": ambiguous_reports})
    analysis = store.analyze_batch(2)
    assert analysis["status"] == "ambiguous"
    token = appmod.csv_token(analysis)
    res = c.get(f"/batches/2/csv?token={token}")
    assert res.status_code == 409
    page = c.get("/batches/2").get_data(as_text=True)
    assert "新表 A" in page and "新表 B" in page
    assert "暂不提供 CSV" in page


def test_reorder_changes_verdict(client):
    c, appmod = client
    load(c, appmod, {"name": "B", "type_names": names, "new_order": [0, 1, 2, 3],
                     "reports": ambiguous_reports})
    assert store.analyze_batch(1)["status"] == "ambiguous"
    r = c.post("/batches/1/reorder", data={"ord": ["1", "0", "2", "3"]})
    assert r.status_code == 302
    assert store.analyze_batch(1)["new_order"] == [1, 0, 2, 3]


def test_replacement_rejection_keeps_original(client):
    c, appmod = client
    load(c, appmod, {"name": "A", "type_names": names, "new_order": [1, 3, 2, 0],
                     "reports": unique_reports})
    before = store.get_batch(1)["reports"]
    # send an impossible replacement for R-0712
    bad = {"report_no": "R-0712", "raw_order": "1,0,2,3",
           "pass_count": "5", "count": ["999", "9", "2", "2"]}
    r = c.post("/batches/1/reports", data=bad, follow_redirects=True)
    page = r.get_data(as_text=True)
    assert "退回换报" in page
    after = store.get_batch(1)["reports"]
    assert [(x["report_no"], x["counts"]) for x in after] == \
           [(x["report_no"], x["counts"]) for x in before]
    log = store.audit_log(1)
    assert any(a["action"] == "reject_report" for a in log)


def test_valid_insert_and_pass_mismatch(client):
    c, appmod = client
    r = c.post("/batches", data={
        "name": "C", "type_name": names, "new_order": "0,1,2,3"})
    assert r.status_code == 302
    good = {"report_no": "X1", "raw_order": "3,1,2,0", "pass_count": "2",
            "count": ["0", "5", "1", "2"]}
    assert c.post("/batches/1/reports", data=good, follow_redirects=True).status_code == 200
    mismatch = {"report_no": "X2", "raw_order": "2,1,0,3", "pass_count": "3",
                "count": ["0", "3", "5", "0"]}
    page = c.post("/batches/1/reports", data=mismatch, follow_redirects=True).get_data(as_text=True)
    assert "退回换报" in page and "X1" in page
    assert [x["report_no"] for x in store.get_batch(1)["reports"]] == ["X1"]


def test_new_batch_validation_and_max_six_types(client):
    c, appmod = client
    r = c.post("/batches", data={"name": "D", "type_name": [f"T{i}" for i in range(7)]})
    assert r.status_code == 400
    page = r.get_data(as_text=True)
    assert "至多 6 类" in page or "1..6" in page
    r2 = c.post("/batches", data={"name": "E", "type_name": ["同", "同"]})
    assert r2.status_code == 400


def test_import_rolls_back_on_conflict(client):
    c, appmod = client
    bad = {"name": "Z", "type_names": names, "new_order": [0, 1, 2, 3],
           "reports": [
               {"report_no": "R1", "order": [0, 1, 2, 3], "counts": [1, 1, 1, 1], "pass_count": 2},
               {"report_no": "R2", "order": [0, 1, 2, 3], "counts": [1, 1, 1, 1], "pass_count": 3},
           ]}
    r = load(c, appmod, bad)
    assert r.status_code == 302
    page = c.get("/").get_data(as_text=True)
    assert "导入" in page or "冲突" in page
    assert store.list_batches() == []


def test_sample_route_loads_and_survives_reset(client):
    c, appmod = client
    r = c.post("/samples/batch_unique.json")
    assert r.status_code == 302
    assert store.list_batches()[0]["name"].startswith("样例A")
    r2 = c.post("/samples/batch_ambiguous.json")
    assert r2.status_code == 302
    assert len(store.list_batches()) == 2
    assert store.analyze_batch(2)["status"] == "ambiguous"


def test_empty_batch_page_and_health(client):
    c, appmod = client
    c.post("/batches", data={"name": "E", "type_name": ["A", "B"]})
    page = c.get("/batches/1").get_data(as_text=True)
    assert "还没有报表" in page
    assert c.get("/healthz").get_json() == {"ok": True}
