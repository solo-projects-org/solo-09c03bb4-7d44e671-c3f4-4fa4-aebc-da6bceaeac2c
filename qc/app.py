"""Flask web UI for unified legacy-report defect attribution."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os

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


@app.before_request
def _ensure_db():
    if not store._schema_ready:
        store.init_db()


def _parse_int(raw, field, minimum=0, maximum=None):
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{field}必须是非负整数")
    if v < minimum or (maximum is not None and v > maximum):
        raise ValueError(f"{field}超出允许范围")
    return v


def _parse_order(raw, n):
    raw = (raw or "").strip()
    if not raw:
        return list(range(n))
    try:
        order = [int(x) for x in raw.replace("，", ",").replace(" ", ",").split(",") if x]
    except ValueError:
        raise ValueError("归因顺序须为逗号分隔的类别序号")
    return list(engine.validate_order(order, n))


# --------------------------------------------------------------------------
# pages
# --------------------------------------------------------------------------

@app.get("/")
def index():
    batches = store.list_batches()
    return render_template("index.html", batches=batches, samples=_samples())


@app.post("/batches")
def create_batch():
    names = [x for x in request.form.getlist("type_name") if x.strip()]
    pass_count = request.form.get("pass_count", "0")  # only used to prefill first report
    try:
        n = len(names)
        order = _parse_order(request.form.get("new_order", ""), n)
        batch_id = store.create_batch(request.form.get("name", ""), names, order)
        flash("批次已创建。逐张录入报表，系统会即时校验可复算性。", "ok")
        return redirect(url_for("batch_detail", batch_id=batch_id))
    except (ValueError, TypeError) as exc:
        flash(str(exc), "err")
        shown = request.form.getlist("type_name")
        shown += [""] * (engine.MAX_TYPES - len(shown))
        return render_template(
            "new_batch.html",
            names=shown[: engine.MAX_TYPES],
            pass_count=pass_count,
            new_order=request.form.get("new_order", ""),
            max_types=engine.MAX_TYPES,
        ), 400


SAMPLE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


def _samples() -> list[dict]:
    out = []
    if os.path.isdir(SAMPLE_DIR):
        for fn in sorted(os.listdir(SAMPLE_DIR)):
            if fn.endswith(".json"):
                with open(os.path.join(SAMPLE_DIR, fn), encoding="utf-8") as fh:
                    data = json.load(fh)
                out.append({"file": fn, "name": data.get("name", fn), "payload": data})
    return out


@app.post("/samples/<name>")
def load_sample(name):
    safe = "".join(ch for ch in name if ch.isalnum() or ch in "._-")
    path = os.path.join(SAMPLE_DIR, safe)
    if not safe.endswith(".json") or not os.path.isfile(path):
        abort(404)
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        batch_id = store.import_batch(payload)
        flash(f"样例已载入：{payload.get('name', safe)}", "ok")
        return redirect(url_for("batch_detail", batch_id=batch_id))
    except ValueError as exc:
        flash(str(exc), "err")
        return redirect(url_for("index"))


@app.get("/batches/new")
def new_batch():
    return render_template(
        "new_batch.html",
        names=["", "", "", "", "", ""],
        pass_count="0",
        new_order="",
        max_types=engine.MAX_TYPES,
    )


@app.get("/batches/<int:batch_id>")
def batch_detail(batch_id):
    batch = store.get_batch(batch_id)
    if batch is None:
        abort(404)
    analysis = store.analyze_batch(batch_id)
    return render_template(
        "batch.html",
        batch=batch,
        analysis=analysis,
        audit=store.audit_log(batch_id, limit=40),
        max_types=engine.MAX_TYPES,
        n=len(batch["type_names"]),
    )


@app.post("/batches/<int:batch_id>/reports")
def save_report(batch_id):
    batch = store.get_batch(batch_id)
    if batch is None:
        abort(404)
    n = len(batch["type_names"])
    try:
        order = _parse_order(request.form.get("raw_order", ""), n)
        counts = [_parse_int(v, "首因件数", 0, engine.MAX_COUNT)
                  for v in request.form.getlist("count")]
        pass_count = _parse_int(request.form.get("pass_count", "0"), "全过件数", 0, engine.MAX_COUNT)
        result = store.upsert_report(
            batch_id, request.form.get("report_no", ""), order, counts, pass_count
        )
        report_no = request.form.get("report_no", "").strip()
        if result["accepted"]:
            flash(f"报表已保存：{report_no}", "ok")
        else:
            detail = "、".join(result["conflict_reports"])
            flash(result["message"] + (f" 冲突报表：{detail}" if detail else ""), "err")
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(url_for("batch_detail", batch_id=batch_id))


@app.post("/batches/<int:batch_id>/reports/<report_no>/delete")
def remove_report(batch_id, report_no):
    store.delete_report(batch_id, report_no)
    flash(f"已删除报表 {report_no}", "ok")
    return redirect(url_for("batch_detail", batch_id=batch_id))


@app.post("/batches/<int:batch_id>/reorder")
def reorder(batch_id):
    batch = store.get_batch(batch_id)
    if batch is None:
        abort(404)
    n = len(batch["type_names"])
    try:
        raw = [x for x in request.form.getlist("ord") if str(x).strip()]
        order = list(engine.validate_order([int(x) for x in raw], n))
        store.set_new_order(batch_id, order)
        flash("归因顺序已更新。", "ok")
    except (ValueError, TypeError) as exc:
        flash(str(exc), "err")
    return redirect(url_for("batch_detail", batch_id=batch_id))


@app.post("/batches/<int:batch_id>/rename")
def rename(batch_id):
    try:
        store.rename_batch(batch_id, request.form.get("name", ""))
        flash("批次名称已更新。", "ok")
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(url_for("batch_detail", batch_id=batch_id))


@app.post("/batches/<int:batch_id>/delete")
def remove_batch(batch_id):
    store.delete_batch(batch_id)
    flash("批次已删除。", "ok")
    return redirect(url_for("index"))


@app.get("/batches/<int:batch_id>/csv")
def export_csv(batch_id):
    batch = store.get_batch(batch_id)
    if batch is None:
        abort(404)
    analysis = store.analyze_batch(batch_id)
    if analysis["status"] != "unique":
        abort(409, description="当前批次不能由唯一的新表复算，不提供 CSV。"
                              "请回到批次页查看两张新表及各自的组合分布。")
    if request.args.get("token") != csv_token(analysis):
        abort(409, description="分析结果已变化，请刷新批次页后重新下载。")
    names = batch["type_names"]
    order = analysis["new_order"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["归因名次", "缺陷类别", "首因件数"])
    for rank, i in enumerate(order, start=1):
        w.writerow([rank, names[i], analysis["new_counts"][i]])
    w.writerow(["", "全过件数", analysis["pass_count"]])
    w.writerow(["", "合计件数", analysis["pass_count"] + sum(analysis["new_counts"])])
    payload = "\ufeff" + buf.getvalue()  # BOM so Excel opens UTF-8 correctly
    return Response(
        payload,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="batch_{batch_id}_unified.csv"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/batches/<int:batch_id>/export.json")
def export_json(batch_id):
    payload = store.export_batch(batch_id)
    return Response(
        json.dumps(payload, ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": f'attachment; filename="batch_{batch_id}.json"'},
    )


@app.post("/import")
def import_json():
    raw = request.form.get("payload", "")
    try:
        payload = json.loads(raw)
        batch_id = store.import_batch(payload)
        flash("批次已导入。", "ok")
        return redirect(url_for("batch_detail", batch_id=batch_id))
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


def csv_token(analysis) -> str:
    """Short content hash binding a download to the analysis just shown."""
    basis = json.dumps(
        [analysis["new_order"], analysis["new_counts"], analysis["pass_count"]],
        sort_keys=True,
    )
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


app.jinja_env.globals["csv_token"] = csv_token


@app.errorhandler(409)
def conflict_page(err):
    return render_template("conflict.html", message=getattr(err, "description", "冲突")), 409


if __name__ == "__main__":
    store.init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
