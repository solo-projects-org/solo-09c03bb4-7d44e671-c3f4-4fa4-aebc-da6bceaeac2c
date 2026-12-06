"""Acceptance-level checks against the running server.

Run with:  QC_BASE=http://127.0.0.1:5057 python3 tests/smoke_http.py
(development-only; not collected by pytest)
"""

import csv
import io
import json
import os
import sys
import urllib.request
import urllib.parse

BASE = os.environ.get("QC_BASE", "http://127.0.0.1:5057")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(NoRedirect)


def req(method, path, data=None):
    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = urllib.parse.urlencode(data, doseq=True).encode()
        else:
            body = data
    r = urllib.request.Request(BASE + path, data=body, method=method)
    try:
        with _opener.open(r, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8-sig"), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8-sig", "replace"), dict(e.headers)


def ok(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        sys.exit(1)


status, page, _ = req("GET", "/healthz")
ok(status == 200, "healthz")

# unique sample
status, _, _ = req("POST", "/samples/batch_unique.json")
ok(status == 302, "unique sample imports")

status, page, _ = req("GET", "/batches/1")
ok("可唯一复算" in page, "unique verdict shown")
import re

m = re.search(r"token=([0-9a-f]+)", page)
ok(m, "CSV token present")
token = m.group(1)
status, body, _ = req("GET", f"/batches/1/csv?token={token}")
ok(status == 200, "CSV downloads with fresh token")
rows = list(csv.reader(io.StringIO(body)))
ok(rows[0] == ["归因名次", "缺陷类别", "首因件数"], "CSV header")
ok(rows[-1] == ["", "合计件数", "28"], "CSV total 28")
status, _, _ = req("GET", "/batches/1/csv")
ok(status == 409, "CSV refused without token")

# ambiguous sample
status, _, _ = req("POST", "/samples/batch_ambiguous.json")
ok(status == 302, "ambiguous sample imports")
status, page, _ = req("GET", "/batches/2")
ok("新表 A" in page and "新表 B" in page, "both new tables shown")
ok("暂不提供 CSV" in page, "CSV withheld message")
status, _, _ = req("GET", "/batches/2/csv?token=deadbeef")
ok(status == 409, "ambiguous CSV refused")

# reorder flips verdict
status, _, _ = req("POST", "/batches/2/reorder",
                   [("ord", "1"), ("ord", "3"), ("ord", "2"), ("ord", "0")])
ok(status == 302, "reorder accepted")
status, page, _ = req("GET", "/batches/2")
ok("可唯一复算" in page, "reorder yields unique verdict")

# reject bad whole-report replacement, original kept
before = req("GET", "/batches/2/export.json")[1]
status, _, _ = req("POST", "/batches/2/reports", {
    "report_no": "R-0802", "raw_order": "2,1,0,3", "pass_count": "3",
    "count": ["0", "3", "5", "0"],
})
ok(status == 302, "bad replacement rejected with redirect")
after = req("GET", "/batches/2/export.json")[1]
ok(json.loads(before)["reports"] == json.loads(after)["reports"], "original archive unchanged")

print("all HTTP smoke checks passed")
