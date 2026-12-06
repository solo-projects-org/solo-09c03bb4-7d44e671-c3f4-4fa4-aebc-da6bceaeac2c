"""SQLite 持久化：质检报表、拆箱清单、操作留痕。

一致性约定：
- 报表按批次号整份保存/替换/删除，单次写入是一个事务，提交即生效；
- 拆箱清单按原批整份校验、整份替换；校验失败只写留痕，**沿用原清单**；
- 供数查询在**同一个读事务**内取清单与报表（WAL 快照），取数期间
  换报/删报/换清单可正常提交、互不被阻塞；新查询自然按新档出数。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

try:
    from . import engine
except ImportError:  # flat script mode
    import engine

DB_PATH = os.environ.get("QC_DB_PATH", os.path.join(os.path.dirname(__file__), "qc.sqlite3"))

_lock = threading.Lock()
_schema_ready = False


def _connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_PATH, timeout=30, check_same_thread=False,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: str | None = None) -> None:
    global _schema_ready
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reports (
                    batch_no   TEXT PRIMARY KEY,
                    total      INTEGER NOT NULL,
                    pass_count INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lists (
                    root       TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS list_rows (
                    root   TEXT NOT NULL REFERENCES lists(root) ON DELETE CASCADE,
                    seq    INTEGER NOT NULL,
                    parent TEXT NOT NULL,
                    child  TEXT NOT NULL,
                    PRIMARY KEY (root, seq)
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    action     TEXT NOT NULL,
                    subject    TEXT NOT NULL,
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


def _audit(conn, action: str, subject: str, detail) -> None:
    conn.execute(
        "INSERT INTO audit (action, subject, detail, created_at) VALUES (?,?,?,?)",
        (action, subject, json.dumps(detail, ensure_ascii=False), _now()),
    )


# --------------------------------------------------------------------------
# 质检报表
# --------------------------------------------------------------------------

def save_report(batch_no, total, pass_count, path: str | None = None) -> dict:
    """登记或整份换报：同批次号的报表被整体替换，提交即生效。"""
    batch_no = engine.validate_batch_no(batch_no)
    total, pass_count = engine.validate_report(total, pass_count)
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            ts = _now()
            conn.execute(
                "INSERT INTO reports (batch_no, total, pass_count, updated_at)"
                " VALUES (?,?,?,?)"
                " ON CONFLICT(batch_no) DO UPDATE SET"
                "   total=excluded.total, pass_count=excluded.pass_count,"
                "   updated_at=excluded.updated_at",
                (batch_no, total, pass_count, ts),
            )
            _audit(conn, "save_report", batch_no,
                   {"total": total, "pass_count": pass_count})
            conn.commit()
        finally:
            conn.close()
    return {"batch_no": batch_no, "total": total, "pass_count": pass_count}


def delete_report(batch_no, path: str | None = None) -> bool:
    batch_no = engine.validate_batch_no(batch_no)
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT total, pass_count FROM reports WHERE batch_no=?",
                (batch_no,),
            ).fetchone()
            if row is not None:
                _audit(conn, "delete_report", batch_no,
                       {"total": row["total"], "pass_count": row["pass_count"]})
                conn.execute("DELETE FROM reports WHERE batch_no=?", (batch_no,))
            conn.commit()
        finally:
            conn.close()
    return row is not None


def list_reports(path: str | None = None) -> list[dict]:
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT batch_no, total, pass_count, updated_at"
            " FROM reports ORDER BY batch_no"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# 拆箱清单
# --------------------------------------------------------------------------

def save_list(root, rows, path: str | None = None) -> dict:
    """整份登记/更换拆箱清单。

    校验失败：只写一条留痕，原清单原封不动（沿用原清单）。
    校验通过：``BEGIN IMMEDIATE`` 内整份替换并写留痕。
    """
    try:
        root, norm = engine.validate_list(root, rows)
    except ValueError as exc:
        with _lock:
            conn = _connect(path)
            try:
                _audit(conn, "reject_list", str(root).strip() or "(空)",
                       {"error": str(exc),
                        "rows": [repr(r) for r in list(rows)[:20]]})
                conn.commit()
            finally:
                conn.close()
        return {"saved": False, "error": str(exc)}
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            ts = _now()
            conn.execute(
                "INSERT INTO lists (root, created_at, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(root) DO UPDATE SET updated_at=excluded.updated_at",
                (root, ts, ts),
            )
            conn.execute("DELETE FROM list_rows WHERE root=?", (root,))
            conn.executemany(
                "INSERT INTO list_rows (root, seq, parent, child) VALUES (?,?,?,?)",
                [(root, i, p, c) for i, (p, c) in enumerate(norm, start=1)],
            )
            _audit(conn, "save_list", root,
                   {"rows": [[p, c] for p, c in norm]})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return {"saved": True, "error": None, "rows": len(norm)}


def delete_list(root, path: str | None = None) -> bool:
    root = engine.validate_batch_no(root, "原批号")
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT parent, child FROM list_rows WHERE root=? ORDER BY seq",
                (root,),
            ).fetchall()
            existed = conn.execute(
                "SELECT 1 FROM lists WHERE root=?", (root,)).fetchone() is not None
            if existed:
                _audit(conn, "delete_list", root,
                       {"rows": [[r["parent"], r["child"]] for r in rows]})
                conn.execute("DELETE FROM lists WHERE root=?", (root,))
            conn.commit()
        finally:
            conn.close()
    return existed


def get_list(root, path: str | None = None) -> list[tuple[str, str]]:
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT parent, child FROM list_rows WHERE root=? ORDER BY seq",
            (root,),
        ).fetchall()
    finally:
        conn.close()
    return [(r["parent"], r["child"]) for r in rows]


def list_meta(root, path: str | None = None) -> dict | None:
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT root, created_at, updated_at FROM lists WHERE root=?",
            (root,),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row is not None else None


def list_lists(path: str | None = None) -> list[dict]:
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT l.root, l.created_at, l.updated_at,"
            "       (SELECT COUNT(*) FROM list_rows r WHERE r.root=l.root) AS rows"
            " FROM lists l ORDER BY l.root"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# 供数查询（单读事务快照）
# --------------------------------------------------------------------------

def read_snapshot(conn: sqlite3.Connection, root: str):
    """在调用方打开的读事务内取清单与相关报表（供快照一致性测试复用）。"""
    rows = [(r["parent"], r["child"]) for r in conn.execute(
        "SELECT parent, child FROM list_rows WHERE root=? ORDER BY seq", (root,))]
    nodes = {root}
    for parent, child in rows:
        nodes.add(parent)
        nodes.add(child)
    reports = {}
    if nodes:
        marks = ",".join("?" * len(nodes))
        for r in conn.execute(
                f"SELECT batch_no, total, pass_count FROM reports"
                f" WHERE batch_no IN ({marks})", sorted(nodes)):
            reports[r["batch_no"]] = (r["total"], r["pass_count"])
    list_row = conn.execute(
        "SELECT updated_at FROM lists WHERE root=?", (root,)).fetchone()
    return rows, reports, list_row


def fetch_supply(root, path: str | None = None) -> dict:
    """一次查询 = 同一个读事务里的清单 + 报表快照。

    WAL 模式下该读事务不阻塞并发换报/换清单，本次取数也不受其干扰。
    """
    root = engine.validate_batch_no(root, "原批号")
    conn = _connect(path)
    try:
        conn.execute("BEGIN")   # 读快照开始于事务内第一条 SELECT
        try:
            rows, reports, list_row = read_snapshot(conn, root)
        finally:
            conn.commit()
    finally:
        conn.close()
    result = engine.supply_rows(root, rows, reports)
    result["has_list"] = list_row is not None
    result["list_updated_at"] = list_row["updated_at"] if list_row else None
    result["list_size"] = len(rows)
    return result


# --------------------------------------------------------------------------
# 留痕 / 导入
# --------------------------------------------------------------------------

def audit_log(subject: str | None = None, limit: int = 200,
              path: str | None = None) -> list[dict]:
    conn = _connect(path)
    try:
        if subject is None:
            rows = conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM audit WHERE subject=? ORDER BY id DESC LIMIT ?",
                (subject, limit)).fetchall()
    finally:
        conn.close()
    return [
        {"id": r["id"], "action": r["action"], "subject": r["subject"],
         "detail": json.loads(r["detail"]), "created_at": r["created_at"]}
        for r in rows
    ]


def import_bundle(payload: dict, path: str | None = None) -> str:
    """导入一份样例/档案：先整体校验，再在一个事务里写入报表与清单。"""
    if not isinstance(payload, dict):
        raise ValueError("导入内容必须是 JSON 对象")
    root, norm = engine.validate_list(payload.get("root", ""),
                                      payload.get("rows") or [])
    parsed = []
    seen = set()
    for rep in payload.get("reports") or []:
        if not isinstance(rep, dict):
            raise ValueError("报表项必须是对象")
        no = engine.validate_batch_no(rep.get("batch_no", ""))
        if no in seen:
            raise ValueError(f"报表批次号重复：{no}")
        seen.add(no)
        total, passed = engine.validate_report(rep.get("total"), rep.get("pass_count"))
        parsed.append((no, total, passed))
    with _lock:
        conn = _connect(path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            ts = _now()
            for no, total, passed in parsed:
                conn.execute(
                    "INSERT INTO reports (batch_no, total, pass_count, updated_at)"
                    " VALUES (?,?,?,?)"
                    " ON CONFLICT(batch_no) DO UPDATE SET"
                    "   total=excluded.total, pass_count=excluded.pass_count,"
                    "   updated_at=excluded.updated_at",
                    (no, total, passed, ts),
                )
            conn.execute(
                "INSERT INTO lists (root, created_at, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(root) DO UPDATE SET updated_at=excluded.updated_at",
                (root, ts, ts),
            )
            conn.execute("DELETE FROM list_rows WHERE root=?", (root,))
            conn.executemany(
                "INSERT INTO list_rows (root, seq, parent, child) VALUES (?,?,?,?)",
                [(root, i, p, c) for i, (p, c) in enumerate(norm, start=1)],
            )
            _audit(conn, "import_bundle", root,
                   {"reports": len(parsed), "rows": len(norm)})
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return root
