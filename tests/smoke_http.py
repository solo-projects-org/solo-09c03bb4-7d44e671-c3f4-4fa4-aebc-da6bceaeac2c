"""针对运行中服务端的验收检查（需一个空数据库的服务）。

用法：  QC_BASE=http://127.0.0.1:5057 python3 -I tests/smoke_http.py
（开发验收用，pytest 不收集本文件）
"""

import csv
import io
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("QC_BASE", "http://127.0.0.1:5057")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(NoRedirect)


def req(method, path, data=None):
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data, doseq=True).encode()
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


status, _, _ = req("GET", "/healthz")
ok(status == 200, "healthz")

# --- 样例A：全部核上，供到最细子批 ---------------------------------------
status, _, headers = req("POST", "/samples/tree_ok.json")
ok(status == 302, "样例A载入")
loc = headers.get("Location", "")
ok("/supply/ZG-P1000" in loc, "样例A跳转到供数页")

status, page, _ = req("GET", "/supply/ZG-P1000")
ok(status == 200 and "ZG-P1000-A1" in page and "ZG-P1000-B" in page, "样例A供数行正确")
ok("拆分核不上" not in page, "样例A无核不上行")

status, body, headers = req("GET", "/supply/ZG-P1000/csv")
rows = list(csv.reader(io.StringIO(body)))
ok(status == 200 and rows[0] == ["原批号", "供数批号", "总件数", "全过件数", "核对说明"], "CSV 表头")
ok(rows[-1][:4] == ["ZG-P1000", "合计", "100", "60"], "CSV 合计=原批两项件数")
ok("attachment" in headers.get("Content-Disposition", ""), "CSV 作为附件下载")

# --- 样例B：一支缺报，其余分支照常细分 ------------------------------------
status, _, _ = req("POST", "/samples/tree_partial.json")
ok(status == 302, "样例B载入")
status, page, _ = req("GET", "/supply/ZG-P2000")
ok("缺报子批：ZG-P2000-Y2" in page, "样例B列出缺报子批")
ok("ZG-P2000-X1" in page and "ZG-P2000-X2" in page, "样例B另一支照常细分")

# 补录缺报的子批 → 新查询按新档出数
status, _, _ = req("POST", "/reports",
                   {"batch_no": "ZG-P2000-Y2", "total": "30", "pass_count": "24"})
ok(status == 302, "补录 Y2 报表")
status, page, _ = req("GET", "/supply/ZG-P2000")
ok("缺报子批" not in page and "ZG-P2000-Y2" in page, "补报后 Y 支继续细分")

# 删档生效 → 又核不上
status, _, _ = req("POST", "/reports/ZG-P2000-Y1/delete")
ok(status == 302, "删除 Y1 报表")
status, body, _ = req("GET", "/supply/ZG-P2000/csv")
ok("缺报子批：ZG-P2000-Y1" in body, "删档后 CSV 按新档出数")

# --- 样例C：总件数对不上，拆分前一行供数 ----------------------------------
status, _, _ = req("POST", "/samples/tree_mismatch.json")
ok(status == 302, "样例C载入")
status, page, _ = req("GET", "/supply/ZG-P3000")
ok("总件数对不上：上级 100 ≠ 子批合计 95" in page, "样例C列出对不上的件数项")
ok("全过件数对不上" not in page, "样例C全过件数核上不误报")

# --- 回退：整份更换为非法清单，沿用原清单 ----------------------------------
status, before, _ = req("GET", "/supply/ZG-P1000/csv")
status, page, _ = req("POST", "/lists/ZG-P1000",
                      {"rows": "ZG-P1000,ZG-P1000-A\nZG-P1000-A,ZG-P1000"})
ok(status == 400, "非法清单被拒（400）")
ok("沿用原清单" in page, "页面提示沿用原清单")
status, after, _ = req("GET", "/supply/ZG-P1000/csv")
ok(before == after, "拒绝后供数结果不变（原清单仍在）")

# 合法整份更换生效
status, _, _ = req("POST", "/lists/ZG-P1000", {"rows": "ZG-P1000,ZG-P1000-B"})
ok(status == 302, "合法整份更换被接受")
status, page, _ = req("GET", "/supply/ZG-P1000")
ok("子批合计 40" in page, "更换后按新清单核对")

# --- 原批缺报：只显示待补 -------------------------------------------------
status, page, _ = req("GET", "/supply/ZG-NONE")
ok(status == 200 and "待补" in page, "原批缺报显示待补")

print("all HTTP smoke checks passed")
