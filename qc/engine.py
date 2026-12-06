"""拆箱清单校验与供数计算（纯函数，不依赖存储层）。

背景：铸件拆箱重编批号后，原批和子批可能同时存在质检报表，数仓把
所有报表直接加总会重复计数。供数规则：

- 每批从任一现行报表取「总件数」「全过件数」两项；
- 从原批出发，某次拆分只有**直属子批都有报表、且两项合计都等于上级**
  才继续向下细分；
- 核不上的拆分由**拆分前的那一行**供数，并列出缺报的子批或对不上的
  件数项；其余分支照常细分；
- 原批缺报时整体「待补」，不出供数行。

不变量：供数行的两项合计恒等于原批报表的两项件数（归纳可证），
数仓加总供数行不会重复计数。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_ROWS = 2000          # 一份清单的最大行数
MAX_BATCH_NO = 64        # 批次号最大长度
MAX_COUNT = 10_000_000   # 单项件数上限

# 批次号：字母/数字/汉字及 . _ - : ，不含空白、逗号、斜杠（要进 URL 与文本行）
_BATCH_NO_RE = re.compile(r"^[\w.\-:]{1,64}$")


def validate_batch_no(value, what="批次号") -> str:
    no = str(value or "").strip()
    if not no:
        raise ValueError(f"{what}不能为空")
    if not _BATCH_NO_RE.match(no):
        raise ValueError(
            f"{what}只能由字母、数字、汉字及 . _ - : 组成，"
            f"长度 1..{MAX_BATCH_NO}，且不含空白、逗号、斜杠：{no!r}"
        )
    return no


def validate_count(value, what) -> int:
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{what}必须是整数")
    if not 0 <= v <= MAX_COUNT:
        raise ValueError(f"{what}超出允许范围 0..{MAX_COUNT}")
    return v


def validate_report(total, pass_count) -> tuple[int, int]:
    total = validate_count(total, "总件数")
    pass_count = validate_count(pass_count, "全过件数")
    if pass_count > total:
        raise ValueError("全过件数不能大于总件数")
    return total, pass_count


def validate_list(root, rows) -> tuple[str, list[tuple[str, str]]]:
    """校验整份拆箱清单，通过时返回规范化的 ``(root, [(上级, 子批), ...])``。

    规则（清单须从原批连成一棵树）：
    - 每行上级、子批都是合法批次号且互不相同；
    - 每个子批在全清单只出现一次（单父）；
    - 原批不能作为子批出现；
    - 所有行都必须挂在原批之下（无环、无连不上的行）。

    空清单合法：表示原批未拆箱。
    """
    root = validate_batch_no(root, "原批号")
    norm: list[tuple[str, str]] = []
    for i, row in enumerate(rows, start=1):
        try:
            parent, child = row
        except (TypeError, ValueError):
            raise ValueError(f"第 {i} 行须为「上级批次号,子批批次号」两个值")
        parent = validate_batch_no(parent, f"第 {i} 行上级批次号")
        child = validate_batch_no(child, f"第 {i} 行子批批次号")
        if parent == child:
            raise ValueError(f"第 {i} 行上级与子批相同：{parent}")
        norm.append((parent, child))
    if len(norm) > MAX_ROWS:
        raise ValueError(f"清单行数超过上限 {MAX_ROWS}")

    children_of: dict[str, list[str]] = {}
    seen_children: set[str] = set()
    for parent, child in norm:
        if child == root:
            raise ValueError(f"原批 {root} 不能作为子批出现")
        if child in seen_children:
            raise ValueError(f"子批 {child} 在清单中出现多次，每个子批只能有一个上级")
        seen_children.add(child)
        children_of.setdefault(parent, []).append(child)

    # 从原批出发遍历。单父约束下，环必然连不到原批，故连通检查同时排除环。
    visited: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        if node in visited:
            continue
        visited.add(node)
        stack.extend(children_of.get(node, ()))
    unreachable = sorted({x for row in norm for x in row if x not in visited})
    if unreachable:
        raise ValueError(
            f"以下批次没有从原批 {root} 连过来（清单须连成一棵树）："
            + "、".join(unreachable)
        )
    return root, norm


@dataclass
class SupplyRow:
    """一行供数：某批在此停住，由它的报表向数仓供数。"""

    batch_no: str
    total: int
    pass_count: int
    stop: str                                # "leaf" | "unreconciled"
    missing: list[str] = field(default_factory=list)      # 缺报的直属子批
    mismatches: list[dict] = field(default_factory=list)  # 对不上的件数项


def supply_rows(root: str, rows, reports: dict) -> dict:
    """计算一个原批的供数结果。

    ``rows``     : 已校验清单 [(上级, 子批), ...]（空清单 = 未拆箱）
    ``reports``  : {批次号: (总件数, 全过件数)}，现行报表快照

    返回 {"root", "status": "pending"|"ok", "rows": [SupplyRow],
          "total", "pass_count"}；供数行按先序遍历顺序排列。
    """
    children_of: dict[str, list[str]] = {}
    for parent, child in rows:
        children_of.setdefault(parent, []).append(child)

    if root not in reports:
        return {"root": root, "status": "pending",
                "rows": [], "total": 0, "pass_count": 0}

    out: list[SupplyRow] = []

    def visit(node: str) -> None:
        total, passed = reports[node]
        kids = children_of.get(node, [])
        if not kids:
            out.append(SupplyRow(node, total, passed, "leaf"))
            return
        missing = [k for k in kids if k not in reports]
        mismatches: list[dict] = []
        if not missing:
            sum_total = sum(reports[k][0] for k in kids)
            sum_pass = sum(reports[k][1] for k in kids)
            if sum_total != total:
                mismatches.append(
                    {"item": "总件数", "parent": total, "children": sum_total})
            if sum_pass != passed:
                mismatches.append(
                    {"item": "全过件数", "parent": passed, "children": sum_pass})
        if missing or mismatches:
            # 拆分核不上：拆分前的那一行供数，本分支不再向下
            out.append(SupplyRow(node, total, passed, "unreconciled",
                                 missing, mismatches))
            return
        for k in kids:          # 本次拆分核上，各分支独立继续细分
            visit(k)

    visit(root)
    return {
        "root": root,
        "status": "ok",
        "rows": out,
        "total": sum(r.total for r in out),
        "pass_count": sum(r.pass_count for r in out),
    }
