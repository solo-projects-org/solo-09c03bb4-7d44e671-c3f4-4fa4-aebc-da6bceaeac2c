# 铸件质检 · 历史报表缺陷归因统合

把同一批次里各自使用不同归因顺序的旧质检报表，统一换算成一张新表。
核心原则：**只有所有相容的缺陷组合分布都得到同一张新表时，才导出 CSV**；
否则网页并列展示两张不同的新表，以及各自能复算旧档的组合分布证据。

## 规则模型

- 至多 6 类缺陷，按位掩码表示一件铸件的缺陷组合（`m=0` 为全过）。
- 每张旧报表有自己的归因顺序 `order`，且每件只归入其组合中**排在最前**的缺陷：
  `counts[i] = Σ x[m]`（`m` 的首因在该报表顺序下是 `i`），`x[0] = 全过件数`。
- 整批所有报表必须由**同一份**非负整数向量 `x` 复算；任何一张破坏可复算性，
  整份换报被退回，原档保留（SQLite 事务内先校验后写入）。
- 新表：`new_counts[i] = Σ x[m]`（首因在新顺序下是 `i`）。
- 判定：对每个类别，在整数可行域上求 `new_counts[i]` 的 min 与 max（HiGHS MILP，
  `scipy.optimize.milp`）。全部极值相同 ⇒ 唯一 ⇒ 允许 CSV；否则取两端最优点作为
  两张不同的新表与两份组合分布证据（每个解都用 Python 整数精确复核，浮点结果不作为
  导出依据）。

## 启动（Docker Compose）

```bash
docker compose up --build -d
# 打开 http://localhost:8050
```

数据卷 `qc-data` 持久化 SQLite（`/data/qc.sqlite3`）。改端口：`QC_PORT=9000 docker compose up -d`。
生产部署请设置 `QC_SECRET_KEY`（默认值只用于本地演示）。

## 可操作样例

首页有「载入样例」按钮，或直接对应：

- `samples/batch_unique.json` —— 两张旧报表，重排后**可唯一复算**：得到新表
  `尺寸超差 9 / 焊缝气孔 9 / 表面划伤 2 / 冲压裂纹 3`，全过 5，合计 28；可下载 CSV。
- `samples/batch_ambiguous.json` —— 两张旧报表，得到**两张不同的新表**
  `[0,5,3,0]` 与 `[8,0,0,0]`，页面并列展示及各自的组合分布；CSV 被拒绝（409）。
  在该批次页把新表顺序改成 `1,3,2,0`，结论会切换为可唯一复算并可下载 CSV。

也可用 curl 快速验证（首次启动后）：

```bash
curl -s -X POST http://localhost:8050/samples/batch_unique.json -L -o /dev/null   # 导入
# 打开 http://localhost:8050/batches/1 ，点「下载新表 CSV」
```

## 页面操作

1. **新建批次**：填 1–6 类缺陷名称（类别不可增减）与新表起始顺序。
2. **录入 / 整份换报**：按报表号保存；报表号存在则整份替换。若新报表使整批复算不可能，
   页面提示「已退回换报，沿用原档」并给出**最小冲突报表集**，数据库保留旧行。
3. **重排归因顺序**：每类一个名次，必须互不相同；保存后整批结论立即重算。
4. **新表 CSV**：只在唯一判定下出现。下载链接带内容指纹（`token`），
   分析结论变了旧链接即 409，避免拿到过期表。
5. **导出 / 导入整份 JSON**：整份批次可跨环境搬运；导入是原子的，中途冲突整体回滚。
6. **操作留痕**：创建、改名、重排、录入、拒绝、删除（含被删内容）全部落审计表。

## 一致性与并发

- 整份换报在 `BEGIN IMMEDIATE` 事务内完成「读取整批 → 校验可复算 → 写入/拒绝」，
  多 worker（Compose 默认 2 个 Gunicorn worker）下也不会出现基于过期批次内容
  的误判；SQLite 开 WAL + busy_timeout。
- 拒绝路径只写审计记录并回滚数据改动，原行保持原值。
- 用 4 个 Gunicorn worker 实测 20 个并发兼容录入全部落库（报表数 22→ 全部保留）、
  10 个并发不兼容录入全部被拒且数据库无污染。

## 本地开发与测试

```bash
python3 -m pip install -r requirements.txt
python3 -m pytest -q tests/          # 17 项：引擎 + Flask 端到端
QC_DB_PATH=/tmp/qc.sqlite3 PORT=5000 python3 wsgi.py

# HTTP 验收（需先启动一个空数据库的服务端）
QC_BASE=http://127.0.0.1:5057 python3 -I tests/smoke_http.py
```

引擎测试用独立的穷举器 `engine.brute_force_solutions` 做交叉校验：
对 2 类小批量的全组合、3 类随机批次（含故意冲突），MILP 判定与穷举的
「新表是否唯一」逐项一致。

## 文件

```
qc/engine.py      归因模型、MILP 判定、精确复算校验、穷举参考实现
qc/store.py       SQLite 持久化、事务式整份换报、审计
qc/app.py         Flask 路由、CSV 导出闸门
qc/templates/     页面
samples/          两份可操作样例
tests/            引擎与网页测试
```

## 已知边界

- 同一个缺陷组合向量是**充分**解释；系统不假设“缺陷间独立”，也不做统计外推。
- 报表数上限 64/批，件数上限 10,000,000，类别上限 6；超限在录入时拒绝。
- 多进程 Gunicorn 下 SQLite 已开 WAL 与 busy_timeout；写入仍是进程内互斥 + 数据库锁，
  适合小团队内网使用，未做跨实例的分布式协调。
