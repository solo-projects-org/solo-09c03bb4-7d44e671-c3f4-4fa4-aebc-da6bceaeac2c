"""Flask 网页：拆箱清单登记、质检报表管理、供数查询与 CSV 下载。"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from urllib.parse import quote

from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

try:
    from . import engine, store
except ImportError:  # running as a flat script (python app.py)
    import engine
    import store

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("QC_SECRET_KEY", "qc-dev-key-change-me")
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

SAMPLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


@app.before_request
def _ensure_db():
    if not store._schema_ready:
        store.init_db()


def _samples() -> list[dict]:
    out = []
    if os.path.isdir(SAMPLE_DIR):
        for fn in sorted(os.listdir(SAMPLE_DIR)):
            if fn.endswith(".json"):
                with open(os.path.join(SAMPLE_DIR, fn), encoding="utf-8") as fh:
                    data = json.load(fh)
                out.append({"file": fn, "name": data.get("name", fn)})
    return out


def parse_rows_text(text: str) -> list[list[str]]:
    """把文本框内容解析成 [[上级, 子批], ...]；空行与 # 注释行忽略。"""
    rows = []
    for lineno, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in re.split(r"[,，、\s]+", line) if p]
        if len(parts) != 2:
            raise ValueError(f"第 {lineno} 行须为「上级批次号,子批批次号」两个值")
        rows.append(parts)
    return rows


def rows_to_text(rows) -> str:
    return "\n".join(f"{p},{c}" for p, c in rows)


def _note(row) -> str:
    """供数行的核对说明（网页与 CSV 共用）。"""
    if row.stop == "leaf":
        return "无下级拆分"
    parts = []
    if row.missing:
        parts.append("缺报子批：" + "、".join(row.missing))
    for m in row.mismatches:
        parts.append(f"{m['item']}对不上：上级 {m['parent']} ≠ 子批合计 {m['children']}")
    return "；".join(parts)


app.jinja_env.globals["note"] = _note


@app.template_filter("jsondump")
def jsondump(value):
    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------
# 页面
# --------------------------------------------------------------------------

@app.get("/")
def index():
    return render_template(
        "index.html",
        lists=store.list_lists(),
        reports=store.list_reports(),
        samples=_samples(),
    )


@app.post("/query")
def query():
    root = (request.form.get("root") or "").strip()
    if not root:
        flash("请输入原批号。", "err")
        return redirect(url_for("index"))
    return redirect(url_for("supply_page", root=root))


@app.get("/supply/<path:root>")
def supply_page(root):
    try:
        result = store.fetch_supply(root)
    except ValueError as exc:
        flash(str(exc), "err")
        return redirect(url_for("index"))
    return render_template("supply.html", result=result)


@app.get("/supply/<path:root>/csv")
def supply_csv(root):
    try:
        result = store.fetch_supply(root)   # 与查询页同一套快照读取
    except ValueError as exc:
        abort(400, description=str(exc))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["原批号", "供数批号", "总件数", "全过件数", "核对说明"])
    if result["status"] == "pending":
        w.writerow([result["root"], "待补", "", "", "原批尚无现行质检报表"])
    else:
        for r in result["rows"]:
            w.writerow([result["root"], r.batch_no, r.total, r.pass_count, _note(r)])
        w.writerow([result["root"], "合计", result["total"], result["pass_count"], ""])
    payload = "\ufeff" + buf.getvalue()  # BOM，Excel 直接打开不乱码
    fname = quote(f"supply_{result['root']}.csv", safe="")
    return Response(
        payload,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{fname}",
            "Cache-Control": "no-store",
        },
    )


# --------------------------------------------------------------------------
# 拆箱清单
# --------------------------------------------------------------------------

@app.get("/lists/<path:root>")
def list_detail(root):
    rows = store.get_list(root)
    return render_template(
        "list_detail.html",
        root=root,
        rows=rows,
        rows_text=rows_to_text(rows),
        meta=store.list_meta(root),
        audit=store.audit_log(subject=root, limit=20),
    )


@app.post("/lists")
def create_list():
    root = (request.form.get("root") or "").strip()
    return _save_list_view(root, request.form.get("rows", ""), is_new=True)


@app.post("/lists/<path:root>")
def replace_list(root):
    return _save_list_view(root, request.form.get("rows", ""), is_new=False)


def _save_list_view(root, rows_text, is_new):
    try:
        rows = parse_rows_text(rows_text)
    except ValueError as exc:
        return _list_save_failed(root, rows_text, str(exc))
    result = store.save_list(root, rows)
    if not result["saved"]:
        return _list_save_failed(root, rows_text, result["error"])
    verb = "登记" if is_new else "整份更换"
    flash(f"清单{verb}成功：{result['rows']} 行，从原批 {root.strip()} 连成一棵树。", "ok")
    return redirect(url_for("list_detail", root=root.strip()))


def _list_save_failed(root, rows_text, error):
    flash(f"清单未通过校验，已沿用原清单。原因：{error}", "err")
    current = store.get_list(root) if root else []
    return render_template(
        "list_detail.html",
        root=root,
        rows=current,
        rows_text=rows_text,
        meta=store.list_meta(root) if root else None,
        audit=store.audit_log(subject=root, limit=20) if root else [],
    ), 400


@app.post("/lists/<path:root>/delete")
def delete_list(root):
    if store.delete_list(root):
        flash(f"已删除原批 {root} 的拆箱清单。", "ok")
    else:
        flash(f"原批 {root} 没有已登记的清单。", "err")
    return redirect(url_for("index"))


# --------------------------------------------------------------------------
# 质检报表
# --------------------------------------------------------------------------

@app.get("/reports")
def reports_page():
    return render_template("reports.html", reports=store.list_reports())


@app.post("/reports")
def save_report():
    try:
        store.save_report(
            request.form.get("batch_no", ""),
            request.form.get("total", ""),
            request.form.get("pass_count", ""),
        )
        flash(f"报表已保存：{(request.form.get('batch_no') or '').strip()}，"
              "新查询与下载即按新档出数。", "ok")
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(url_for("reports_page"))


@app.post("/reports/<path:batch_no>/delete")
def delete_report(batch_no):
    if store.delete_report(batch_no):
        flash(f"已删除报表 {batch_no}，新查询与下载即按新档出数。", "ok")
    else:
        flash(f"报表 {batch_no} 不存在。", "err")
    return redirect(url_for("reports_page"))


# --------------------------------------------------------------------------
# 样例 / 留痕 / 健康检查
# --------------------------------------------------------------------------

@app.post("/samples/<name>")
def load_sample(name):
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "._-")
    path = os.path.join(SAMPLE_DIR, safe)
    if not safe.endswith(".json") or not os.path.isfile(path):
        abort(404)
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        root = store.import_bundle(payload)
        flash(f"样例已载入：{payload.get('name', safe)}", "ok")
        return redirect(url_for("supply_page", root=root))
    except ValueError as exc:
        flash(str(exc), "err")
        return redirect(url_for("index"))


@app.get("/audit")
def audit_page():
    return render_template("audit.html", rows=store.audit_log(limit=200))


@app.get("/healthz")
def healthz():
    store.init_db()
    return {"ok": True}


if __name__ == "__main__":
    store.init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
