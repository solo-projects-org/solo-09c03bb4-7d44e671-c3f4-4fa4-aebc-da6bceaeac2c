"""SQLite persistence for batches and their legacy reports.

A *batch* is one set of legacy reports filed for the same cast/part lot.  Each
report records its own attribution order, first-cause counts and all-pass
count.  All reports of a batch must be reproducible from one shared vector of
defect-combination counts; therefore their all-pass counts must agree, and a
report that breaks reproducibility is rejected whole ("退回换报，沿用原档").

Every accepted write, every rejection and every reorder is appended to an
immutable audit table.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Sequence

try:
    from . import engine
except ImportError:  # flat script mode
    import engine

DB_PATH = os.environ.get("QC_DB_PATH", os.path.join(os.path.dirname(__file__), "qc.sqlite3"))
MAX_REPORTS = 64

_lock = threading.Lock()
_schema_ready = False


def _connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_PATH, timeout=30, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(path: str | None = None) -> None:
    global _schema_ready
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS batches (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    name       TEXT    NOT NULL,
                    type_names TEXT    NOT NULL,
                    new_order  TEXT    NOT NULL,
                    created_at TEXT    NOT NULL,
                    updated_at TEXT    NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reports (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id   INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
                    report_no  TEXT    NOT NULL,
                    ord        TEXT    NOT NULL,
                    counts     TEXT    NOT NULL,
                    pass_count INTEGER NOT NULL,
                    created_at TEXT    NOT NULL,
                    updated_at TEXT    NOT NULL,
                    UNIQUE (batch_id, report_no)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    batch_id   INTEGER,
                    action     TEXT NOT NULL,
                    report_no  TEXT,
                    detail     TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.commit()
        finally:
            conn.close()
        _schema_ready = True


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _audit(conn, batch_id, action, report_no, detail) -> None:
    conn.execute(
        "INSERT INTO audit (batch_id, action, report_no, detail, created_at) VALUES (?,?,?,?,?)",
        (batch_id, action, report_no, json.dumps(detail, ensure_ascii=False), _now()),
    )


# --------------------------------------------------------------------------
# batches
# --------------------------------------------------------------------------

def create_batch(
    name: str,
    type_names: Sequence[str],
    new_order: Sequence[int],
    path: str | None = None,
) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("批次名称不能为空")
    if len(name) > 80:
        raise ValueError("批次名称过长")
    names = [str(n).strip() for n in type_names]
    if not 1 <= len(names) <= engine.MAX_TYPES:
        raise ValueError(f"缺陷类别须为 1..{engine.MAX_TYPES} 类")
    if any(not n for n in names):
        raise ValueError("缺陷类别名称不能为空")
    if len(set(names)) != len(names):
        raise ValueError("缺陷类别名称不能重复")
    if any(len(n) > 40 for n in names):
        raise ValueError("缺陷类别名称过长")
    order = list(engine.validate_order(new_order, len(names)))
    with _lock:
        conn = _connect(path)
        try:
            ts = _now()
            cur = conn.execute(
                "INSERT INTO batches (name, type_names, new_order, created_at, updated_at)"
                " VALUES (?,?,?,?,?)",
                (name, json.dumps(names, ensure_ascii=False), json.dumps(order), ts, ts),
            )
            conn.commit()
            _audit(conn, int(cur.lastrowid), "create_batch", None,
                   {"name": name, "type_names": names, "new_order": order})
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()


def list_batches(path: str | None = None) -> list[dict]:
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT b.*, (SELECT COUNT(*) FROM reports r WHERE r.batch_id=b.id) AS report_count"
            " FROM batches b ORDER BY b.id DESC"
        ).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "type_names": json.loads(r["type_names"]),
            "new_order": json.loads(r["new_order"]),
            "report_count": r["report_count"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def get_batch(batch_id: int, path: str | None = None) -> dict | None:
    conn = _connect(path)
    try:
        row = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        if row is None:
            return None
        reps = conn.execute(
            "SELECT * FROM reports WHERE batch_id=? ORDER BY id", (batch_id,)
        ).fetchall()
    finally:
        conn.close()
    return {
        "id": row["id"],
        "name": row["name"],
        "type_names": json.loads(row["type_names"]),
        "new_order": json.loads(row["new_order"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "reports": [
            {
                "id": r["id"],
                "report_no": r["report_no"],
                "order": json.loads(r["ord"]),
                "counts": json.loads(r["counts"]),
                "pass_count": r["pass_count"],
                "updated_at": r["updated_at"],
            }
            for r in reps
        ],
    }


def set_new_order(batch_id: int, order: Sequence[int], path: str | None = None) -> None:
    with _lock:
        conn = _connect(path)
        try:
            row = conn.execute("SELECT type_names, new_order FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise ValueError("批次不存在")
            n = len(json.loads(row["type_names"]))
            order = list(engine.validate_order(order, n))
            conn.execute(
                "UPDATE batches SET new_order=?, updated_at=? WHERE id=?",
                (json.dumps(order), _now(), batch_id),
            )
            _audit(conn, batch_id, "reorder", None,
                   {"from": json.loads(row["new_order"]), "to": order})
            conn.commit()
        finally:
            conn.close()


def rename_batch(batch_id: int, name: str, path: str | None = None) -> None:
    name = (name or "").strip()
    if not name:
        raise ValueError("批次名称不能为空")
    if len(name) > 80:
        raise ValueError("批次名称过长")
    with _lock:
        conn = _connect(path)
        try:
            row = conn.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone()
            if row is None:
                raise ValueError("批次不存在")
            conn.execute("UPDATE batches SET name=?, updated_at=? WHERE id=?",
                         (name, _now(), batch_id))
            _audit(conn, batch_id, "rename", None, {"name": name})
            conn.commit()
        finally:
            conn.close()


def delete_batch(batch_id: int, path: str | None = None) -> None:
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("DELETE FROM batches WHERE id=?", (batch_id,))
            _audit(conn, batch_id, "delete_batch", None, {})
            conn.commit()
        finally:
            conn.close()


# --------------------------------------------------------------------------
# reports
# --------------------------------------------------------------------------

def specs_for(batch: dict) -> list[engine.ReportSpec]:
    return [
        engine.ReportSpec(
            report_no=r["report_no"],
            order=tuple(r["order"]),
            counts=tuple(r["counts"]),
            pass_count=r["pass_count"],
        )
        for r in batch["reports"]
    ]


def analyze_batch(batch_id: int, new_order: Sequence[int] | None = None,
                  path: str | None = None) -> dict:
    """Run the engine for a stored batch; never mutates storage."""
    batch = get_batch(batch_id, path)
    if batch is None:
        raise ValueError("批次不存在")
    n = len(batch["type_names"])
    order = list(new_order if new_order is not None else batch["new_order"])
    res = engine.analyze(n, specs_for(batch), order, batch["type_names"])
    out = res.as_dict()
    out["new_order"] = list(engine.validate_order(order, n))
    out["labels"] = batch["type_names"]
    return out


def _validate_payload(batch, report_no, order, counts, pass_count):
    n = len(batch["type_names"])
    report_no = (report_no or "").strip()
    if not report_no:
        raise ValueError("报表号不能为空")
    if len(report_no) > 64:
        raise ValueError("报表号过长")
    try:
        order = list(engine.validate_order([int(x) for x in order], n))
    except (ValueError, TypeError):
        raise ValueError("归因顺序必须是全部缺陷类别的一个排列")
    try:
        counts = [int(x) for x in counts]
    except (ValueError, TypeError):
        raise ValueError("首因件数必须是整数")
    if len(counts) != n:
        raise ValueError("首因件数个数与缺陷类别数不符")
    for c in counts:
        if c < 0:
            raise ValueError("首因件数不能为负数")
        if c > engine.MAX_COUNT:
            raise ValueError(f"首因件数超过上限 {engine.MAX_COUNT}")
    try:
        p = int(pass_count)
    except (ValueError, TypeError):
        raise ValueError("全过件数必须是非负整数")
    if p < 0 or p > engine.MAX_COUNT:
        raise ValueError("全过件数超出允许范围")
    return report_no, order, counts, p


def _check_candidate(batch: dict, report_no: str, order, counts, pass_count):
    others = [s for s in specs_for(batch) if s.report_no != report_no]
    candidate = engine.ReportSpec(report_no, tuple(order), tuple(counts), int(pass_count))
    n = len(batch["type_names"])
    if not engine.feasible(n, others + [candidate]):
        return False, engine.minimal_conflict(n, others + [candidate])
    return True, []


def upsert_report(
    batch_id: int,
    report_no: str,
    order: Sequence[int],
    counts: Sequence[int],
    pass_count: int,
    path: str | None = None,
) -> dict:
    """Add or replace one report; reject and keep the old row on conflict.

    The batch is locked with ``BEGIN IMMEDIATE`` before it is read for
    validation, so a concurrent writer (an independent gunicorn worker) cannot
    slip a report in between our validation and our commit.

    Returns {"accepted": bool, "conflict_reports": [...], "message": str}.
    """
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            brow = conn.execute("SELECT id FROM batches WHERE id=?", (batch_id,)).fetchone()
            if brow is None:
                raise ValueError("批次不存在")
            batch = get_batch(batch_id, path)
            existing = conn.execute(
                "SELECT id FROM reports WHERE batch_id=? AND report_no=?",
                (batch_id, report_no),
            ).fetchone()
            report_no, order, counts, pass_count = _validate_payload(
                batch, report_no, order, counts, pass_count
            )
            if existing is None and len(batch["reports"]) >= MAX_REPORTS:
                conn.rollback()
                return {"accepted": False, "conflict_reports": [],
                        "message": f"同一批次报表数已达上限 {MAX_REPORTS}"}
            ok, conflicts = _check_candidate(batch, report_no, order, counts, pass_count)
            if not ok:
                _audit(conn, batch_id, "reject_report", report_no,
                       {"reason": "not_reproducible", "conflict_reports": conflicts,
                        "order": order, "counts": counts, "pass_count": pass_count})
                conn.commit()
                return {
                    "accepted": False,
                    "conflict_reports": conflicts,
                    "message": "新报表与原档无法由同一份缺陷组合件数复算，已退回换报，沿用原档。",
                }
            ts = _now()
            if existing is None:
                conn.execute(
                    "INSERT INTO reports (batch_id, report_no, ord, counts, pass_count,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (batch_id, report_no, json.dumps(order), json.dumps(counts),
                     pass_count, ts, ts),
                )
                action = "insert_report"
            else:
                conn.execute(
                    "UPDATE reports SET ord=?, counts=?, pass_count=?, updated_at=? WHERE id=?",
                    (json.dumps(order), json.dumps(counts), pass_count, ts, existing["id"]),
                )
                action = "replace_report"
            _audit(conn, batch_id, action, report_no,
                   {"order": order, "counts": counts, "pass_count": pass_count})
            conn.commit()
            return {"accepted": True, "conflict_reports": [], "message": "已保存。"}
        except Exception:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


def delete_report(batch_id: int, report_no: str, path: str | None = None) -> None:
    with _lock:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT * FROM reports WHERE batch_id=? AND report_no=?",
                (batch_id, report_no),
            ).fetchone()
            if row is not None:
                _audit(conn, batch_id, "delete_report", report_no,
                       {"order": json.loads(row["ord"]), "counts": json.loads(row["counts"]),
                        "pass_count": row["pass_count"]})
            conn.execute("DELETE FROM reports WHERE batch_id=? AND report_no=?",
                         (batch_id, report_no))
            conn.commit()
        finally:
            conn.close()


def audit_log(batch_id: int | None = None, limit: int = 100,
              path: str | None = None) -> list[dict]:
    conn = _connect(path)
    try:
        if batch_id is None:
            rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit WHERE batch_id=? ORDER BY id DESC LIMIT ?",
                (batch_id, limit),
            ).fetchall()
    finally:
        conn.close()
    return [
        {
            "id": r["id"], "batch_id": r["batch_id"], "action": r["action"],
            "report_no": r["report_no"], "detail": json.loads(r["detail"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# --------------------------------------------------------------------------
# import / export
# --------------------------------------------------------------------------

def export_batch(batch_id: int, path: str | None = None) -> dict:
    b = get_batch(batch_id, path)
    if b is None:
        raise ValueError("批次不存在")
    return {
        "name": b["name"],
        "type_names": b["type_names"],
        "new_order": b["new_order"],
        "reports": [
            {"report_no": r["report_no"], "order": r["order"],
             "counts": r["counts"], "pass_count": r["pass_count"]}
            for r in b["reports"]
        ],
    }


def import_batch(payload: dict, path: str | None = None) -> int:
    """Create a batch plus all reports from an exported payload, or nothing.

    Each report is validated against the rows written by this import before
    the next one is attempted, so a bad report aborts the whole import and
    leaves no partial archive behind.
    """
    if not isinstance(payload, dict):
        raise ValueError("导入内容必须是 JSON 对象")
    try:
        batch_id = create_batch(
            payload.get("name", ""),
            payload.get("type_names") or [],
            payload.get("new_order") or [],
            path,
        )
    except (TypeError, AttributeError) as exc:
        raise ValueError(f"导入结构不合法：{exc}")
    try:
        for rep in payload.get("reports") or []:
            res = upsert_report(
                batch_id,
                rep.get("report_no", ""),
                rep.get("order", []),
                rep.get("counts", []),
                rep.get("pass_count", 0),
                path,
            )
            if not res["accepted"]:
                raise ValueError(
                    f"报表 {rep.get('report_no')} 与批次内容冲突：{res['message']} "
                    + "、".join(res["conflict_reports"])
                )
    except Exception:
        delete_batch(batch_id, path)
        raise
    return batch_id
