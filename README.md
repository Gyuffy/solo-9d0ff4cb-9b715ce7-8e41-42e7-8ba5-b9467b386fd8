# 🧵 拼布拆缝清单（FastAPI + SQLite + Docker Compose）

撤展时，两个班要把合做的拼布分开，**每班带走一整片**。本服务录入布片、各班署名片与最少片数、
每道缝连接的两片和长度，枚举所有分法，给出**两班各自靠留下的缝线连成一片、待拆缝总长最短**的
分法与拆缝清单；老师现场登记实拆（允许拆清单以外的缝），下一份清单按剩下的缝重排；
若已分不出符合要求的两片，则展示**实拆记录与返工提示**。

- 技术栈：FastAPI 0.165 · Pydantic v2 · SQLite（标准库 `sqlite3`）· Uvicorn · Docker Compose
- 规模约束：每份清单最多 **16 块布片**（`2^16 = 65536` 种分法，位掩码 + 连通性判断，秒级完成）
- 交互入口：启动后打开 **http://localhost:8000/docs** 即可试算与登记

---

## 一、需求对照（交付自检）

| 需求 | 实现 | 验证 |
|---|---|---|
| FastAPI 做拆缝清单 | `app/main.py` 全部 REST 接口，`/docs` Swagger 可直接试 | pytest + 32 项 HTTP 自测 |
| SQLite 记实拆 | `cut_records` 表；库文件 `data/quilt.db`（Compose 挂载 `./data`） | 重启客户端后记录仍在（`test_persistence_across_connections`） |
| 最多 16 块等大布片 | `pieces` 上限 16（建单 422、追加 400），编号清单内唯一 | `test_too_many_pieces_rejected`、`test_add_piece_beyond_max_16` |
| 各班要带回的署名片 | `classes.signed_codes` → 求解时强制归属；同一署名片被两班同时索要直接 400 | 多条 API 测试 + 随机对照测试 |
| 各班最少片数 | `min_pieces ≥ 1`，枚举时过滤；两班下限之和 > 片数返回不可行 | `test_min_counts_sum_exceeds_n_infeasible` 等 |
| 每道缝连着哪两片、多长 | `seams(code,a,b,length)`，端点必须存在且不同、长度 > 0；支持同两片间多道缝 | 校验参数化测试 7 例 |
| 每块布都归到一班 | 枚举对全部 n 个顶点赋 0/1，结果 `assignment` 覆盖每片 | 演示/链场景断言全分配 |
| 每班靠**留下的缝线**连成一整片 | 对「未拆缝诱导子图」做位掩码 flood-fill 连通性校验，每班必须连通（单点算连通） | 求解器单测 + 60 组随机图与独立暴力对照 |
| 待拆缝总长最短 | 目标 = 跨班剩余缝长度之和，枚举取最小；同长取拆缝道数最少、再按掩码确定性兜底 | `tests/test_solver.py` 独立参考实现逐例比对 |
| 列出各班布片与还要拆的缝 | 计划返回 `assignment`、`classes[].piece_codes`、`cut_seams[]`（含编号/两端/长度）与总长 | 链场景手算断言 |
| 登记现场拆过的缝，哪怕清单外 | `POST /cuts` 接受清单内任意缝；重复登记幂等；自动标出「上一版清单外多拆的缝」 | `test_cut_planned_and_extra_then_replan_...` |
| 下一份清单按剩下的缝重排 | 每次 `POST /plans` 以「无实拆记录的缝」为剩余图重新求解并保存为新版本，可查历史 | 链场景 S3+S2 拆后重排不可行；撤销后重排可行 |
| 分不出两片时显示实拆记录 + 返工提示 | 不可行响应含 `rework.cut_records`、连通块诊断、中文提示、**最小恢复缝集合（MST 搜索）**与单道恢复候选 | 全拆/多拆场景单测与自测第 [5] 组 |
| 历史版本磁盘占用（每版不再重存全部备注） | 实拆登记写入**不可变存档** `cut_entries`；版本行只在 `plans.cut_entry_ids` 记存档 id 序列，读取时按 id 还原，响应字段逐字不变 | `tests/test_versioned_storage.py`：64 道补记（各 300 位随机备注）+ 每道一次试算，增长 **304 KiB ≤ 384 KiB** |
| 每次试算独立版号、重启后按版号可查 | `plans.id` 自增即版号；存档行永不修改/删除，撤销+换人登记不影响已存版本 | 撤销/重登记/重启后逐字段比对测试 |
| 试算版本对应同一时刻台账 | `POST /plans` 整体在 `BEGIN IMMEDIATE` 事务内读取并落库 | 快照一致性测试（明细/汇总/提示互相对应） |
| 旧库历史版沿用原接口查询 | 启动时自动迁移：`plans` 增加 `cut_entry_ids` 列、新建 `cut_entries`；旧格式行（`cut_entry_ids` 为 NULL）按原样返回 | 旧库迁移测试（手工旧库 + 原接口读取） |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（含健康检查、数据卷、可选 selfcheck profile） | compose YAML 结构校验通过；应用以相同 CMD 经 uvicorn 实测 |
| 在 /docs 试算并登记 | OpenAPI 含全部接口与请求体 schema；`/docs` 200 | `test_health_and_docs`、selfcheck [1] |

---

## 二、用 Docker Compose 启动（推荐交付方式）

```bash
cd /workspace
docker compose up --build        # 首次构建并启动，前台看日志
# 或后台运行：
docker compose up -d --build
```

- 服务地址：http://localhost:8000
- 交互文档：**http://localhost:8000/docs**（ReDoc：http://localhost:8000/redoc）
- 健康检查：http://localhost:8000/api/health → `{"status":"ok","database":true}`
- SQLite 数据持久化在宿主 `./data/quilt.db`（已挂载进容器 `/app/data`），`docker compose down` 不丢数据；
  如需清空记录，删除 `./data/quilt.db*` 后重启。

容器内跑端到端自测（零第三方依赖，只发 HTTP）：

```bash
# 方式 A：对正在运行的服务
docker compose exec quilt-api python scripts/selfcheck.py --base-url http://127.0.0.1:8000

# 方式 B：用 compose 的一次性 selfcheck 服务（自动等待并访问 quilt-api）
docker compose --profile test run --rm selfcheck
```

预期末尾输出：`自测结果：通过 32 项，失败 0 项 🎉`。

> 说明：本交付沙箱内没有 Docker 守护进程（`docker: command not found`，且无 root 安装条件），
> 因此镜像构建/`compose up` 未在本机实际执行；已用与容器相同的启动命令
> `uvicorn app.main:app --host 0.0.0.0 --port 8000` 在本机真实启动并完成全部 HTTP 自测，
> compose 文件通过 YAML 结构校验。详见第六节「实测结果与余项」。

---

## 三、在 /docs 里试算（最快路径）

1. 打开 http://localhost:8000/docs。
2. 找到 **`POST /api/demo/manifest`** → **Try it out** → **Execute**。
   它会创建一份 8 片布、10 道缝、两个班各有署名片与最少片数的演示清单，并**立即返回最优分法**。
   本次实测结果（独立暴力复核一致）：
   - 待拆总长 **12.0**，共 **3 道**：`S3(P3-P4,5)`、`S8(P2-P5,4)`、`S10(P3-P6,3)`；
   - 大一班带走 `P1,P2,P3`（署名片 P1/P2，班内靠 S1/S2 连片，长 14）；
   - 大二班带走 `P4,P5,P6,P7,P8`（署名片 P7/P8，班内 5 道剩余缝连片，长 29）。
3. 用返回的 `manifest.id`（下例记为 `{id}`）调用
   **`POST /api/manifests/{id}/cuts`** 登记实拆（body 里填 `seam_code`，如 `"S3"`）。
   清单外的缝（如 `"S2"`）同样可以登记。
4. 再调 **`POST /api/manifests/{id}/plans`**，即按剩下的缝重排下一版清单；
   若拆得过碎导致无法分两片，响应 `feasible=false` 并带 `rework`（实拆记录 + 返工提示 + 恢复建议）。

### 也可以用 curl 走完整故事（4 片链，结果可手算）

```bash
# 1) 录入：P1-P2 长2，P2-P3 长10，P3-P4 长2；一班署名 P1，二班署名 P4，各至少1片
curl -sS -X POST http://localhost:8000/api/manifests -H 'Content-Type: application/json' -d '{
  "name": "四片链拼布",
  "pieces": [{"code":"P1"},{"code":"P2"},{"code":"P3"},{"code":"P4"}],
  "classes": [
    {"name":"一班","min_pieces":1,"signed_codes":["P1"]},
    {"name":"二班","min_pieces":1,"signed_codes":["P4"]}
  ],
  "seams": [
    {"code":"S1","a":"P1","b":"P2","length":2},
    {"code":"S2","a":"P2","b":"P3","length":10},
    {"code":"S3","a":"P3","b":"P4","length":2}
  ]
}'

# 2) 试算：两个 cost=2 的切法，确定性 tie-break 选 mask 较小者 -> 拆 S3，总长 2
curl -sS -X POST http://localhost:8000/api/manifests/1/plans

# 3) 登记实拆：先拆清单内 S3，又现场多拆清单外 S2（重复登记同一缝是幂等的）
curl -sS -X POST http://localhost:8000/api/manifests/1/cuts -H 'Content-Type: application/json' \
  -d '{"seam_code":"S3","operator":"王老师"}'
curl -sS -X POST http://localhost:8000/api/manifests/1/cuts -H 'Content-Type: application/json' \
  -d '{"seam_code":"S2","operator":"王老师","note":"清单外补拆"}'

# 4) 重排：剩余仅 S1，无法让两班各自连片 -> feasible=false + 返工提示
#    最小返工：恢复 S3（P3-P4）一道，恢复后沿已拆的 S2 分界，新清单待拆总长为 0
curl -sS -X POST http://localhost:8000/api/manifests/1/plans

# 5) 若发现 S3 是误登记，可撤销该条实拆（缝重新计入剩余），再重排
curl -sS -X DELETE http://localhost:8000/api/manifests/1/cuts/3
curl -sS -X POST http://localhost:8000/api/manifests/1/plans
```

增量录入也支持：`POST /api/manifests/{id}/pieces`（追加布片）、
`POST /api/manifests/{id}/seams`（追加缝，`code` 可省略自动编号）。

---

## 四、API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查（含 SQLite） |
| POST | `/api/manifests` | 一次性录入完整清单（布片+两班+缝），201 返回全貌 |
| POST | `/api/demo/manifest` | 创建演示清单并立即试算 |
| GET | `/api/manifests` | 清单列表（含片数/缝数/拆数/最新可行性） |
| GET | `/api/manifests/{id}` | 清单全貌：布片、班级与署名、缝（含 `is_cut`/实拆记录）、实拆记录、汇总、最新计划 |
| POST | `/api/manifests/{id}/pieces` | 追加一块布片（≤16） |
| POST | `/api/manifests/{id}/seams` | 追加一道缝 |
| POST | `/api/manifests/{id}/plans` | **按当前剩余缝试算并保存新一版清单**（核心） |
| GET | `/api/manifests/{id}/plans` | 历次试算版本摘要 |
| GET | `/api/manifests/{id}/plans/latest` | 最新版本 |
| GET | `/api/manifests/{id}/plans/{pid}` | 指定历史版本（完整结果 JSON） |
| POST | `/api/manifests/{id}/cuts` | 登记实拆 `{seam_id 或 seam_code, operator, note}`；幂等 |
| DELETE | `/api/manifests/{id}/cuts/{seam_id}` | 撤销/更正一条实拆登记 |

错误约定：资源不存在 404；跨字段业务校验失败 400（重复编号、署名冲突、最少片数超限、
缝端点非法等）；Pydantic 结构校验失败 422（如布片 >16、长度 ≤0、缺字段）。

---

## 五、算法与数据模型要点

### 求解（`app/solver.py`，纯标准库）

- 掩码 `mask` 第 `i` 位为 1 ⇒ 布片 `i` 归二班，否则归一班；枚举 `0 .. 2^n-1`（n≤16）。
- 每个掩码依次检查：两班片数 ≥ `min_pieces`；署名片强制归属；两班在**未拆缝图**上的
  诱导子图连通（邻接位掩码 + flood-fill，单点连通）。
- 代价 = 两端归属不同的**剩余缝**长度之和（已登记拆除的缝不在图中、不计入本版待拆）。
- 取 `(总长, 跨缝道数, mask)` 字典序最小，保证全局最优且结果确定。
- 不可行时的返工分析：
  - 剩余图连通块诊断（块数 >2 即拆碎）；
  - 对照上一版计划标出「清单外已拆缝」；
  - **最小恢复搜索**：枚举合法二分，把每班在剩余图中的连通块当节点、已拆的班内缝当候选边
    做 Kruskal 最小生成树，得到该分法下所需恢复的缝集；在所有分法中按
    `(恢复道数, 恢复总长, 缝id)` 取最优，并对恢复后的图再跑一次求解给出新清单预案；
  - 另给出「只恢复单道缝即可」的候选列表（按恢复后待拆总长排序）。

### SQLite 表

`manifests`（清单）、`pieces`（布片，清单内 code 唯一）、`classes`（恰好两个班，
`sort_order` 0/1）、`class_signed_pieces`（班-署名片多对多）、`seams`（缝，
两端外键到 pieces，长度 CHECK>0，清单内 code 唯一）、`cut_records`（实拆记录，
`(manifest_id, seam_id)` 唯一，重复登记幂等）、`plans`（每版试算的结果 JSON +
可行性/总长/跨缝 id 冗余列 + `cut_entry_ids` 存档引用列）、
`cut_entries`（实拆**不可变存档**，`(manifest_id, cut_id)` 唯一）。
连接开启外键与 WAL；路径由 `QUILT_DB_PATH` 控制。

### 历史版本的磁盘优化（为什么不随版本重复存备注）

- 问题：不可行版本的返工明细包含**截至当时全部实拆记录**（含 300 位备注），
  若每版整体落库，64 道补记 + 64 次试算将增长约 **2256 KiB**（实测优化前）。
- 方案：实拆登记在保存版本时先写入不可变存档 `cut_entries`（每条登记全库只存一份）；
  版本行的 `result_json` 不再内嵌 `rework.cut_records` / `extra_than_last_plan`，
  只在 `plans.cut_entry_ids` 记录两份存档 id 序列（实拆明细、清单外明细）。
  读取版本时按 id 从存档还原，**响应字段与试算当时逐字相同**。
- 效果：同场景增长 **304 KiB ≤ 384 KiB**（`scripts/storage_check.py` 实测，
  正常停服后计量全部持久文件）。
- 不可变性：存档行永不修改、永不删除；撤销实拆只删当前台账 `cut_records`，
  换人重登记产生新行新存档，历史版本按版号查询不受任何影响。
- 一致性：`POST /plans` 在 `BEGIN IMMEDIATE` 事务内完成全部读取与落库，
  试算期间的并发更正要么整体在版内、要么整体在版外。
- 旧库兼容：启动时自动 `ALTER TABLE plans ADD COLUMN cut_entry_ids` 并创建
  `cut_entries`；旧格式版本行（`cut_entry_ids` 为 NULL）按原接口原样返回。

### 目录

```
app/
  main.py        # FastAPI 路由、异常处理、lifespan、/docs
  schemas.py     # Pydantic 请求模型与校验约束
  database.py    # SQLite 连接与建表
  services.py    # 录入/试算/登记/返工/演示等业务逻辑与 JSON 组装
  solver.py      # 2^n 枚举最优分法、连通性、最小恢复搜索
tests/
  test_solver.py # 求解器单测 + 独立暴力对照 + 60 组随机图 + 16 片性能
  test_api.py    # TestClient 端到端：全流程、校验、持久化、增量录入
  test_versioned_storage.py  # 版本磁盘占用（≤384 KiB）、版号独立、撤销/重登记/重启后
                             # 按版号逐字段一致、快照一致性、旧库迁移兼容
scripts/
  selfcheck.py   # 零依赖 HTTP 自测（可对运行中的服务或 --serve 进程内启动）
  storage_check.py  # 磁盘占用实测：64 道补记 + 逐道试算，正常停服计量，含重启不变性验证
Dockerfile  docker-compose.yml  requirements.txt  requirements-dev.txt
```

---

## 六、实测结果（2026-12-08，本沙箱）

环境：Debian 12 + Python 3.11.2；无系统 pip/Docker，经用户级安装
FastAPI 0.165.2 / Uvicorn 0.56.0 / Pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0。

1. **单元/接口测试：`python -m pytest -q` → `30 passed`**。
   覆盖：链状场景手算最优与确定性 tie-break；星形署名约束；最少片数超限；断图分法；
   拆碎后不可行与恢复提示；全拆需恢复 S1+S3；60 组随机图与**独立写法暴力枚举**
   在最优掩码与总长上逐一一致且满足全部不变量；16 片完全图（120 缝）枚举 65536 掩码
   正确得到 15 条跨边；API 全流程、7 类输入校验、404、幂等登记、撤销、
   SQLite 跨连接持久化、增量录入与 16 片上限；**版本磁盘占用（64 道补记 + 逐道试算，
   增长 304 KiB ≤ 384 KiB）、版号独立、撤销+换人登记+重启后按版号逐字段一致、
   版本快照一致性、旧库迁移后历史版原接口可查**。
2. **端到端自测：`python scripts/selfcheck.py --serve` → 32 项检查全部通过**
   （进程内临时 uvicorn + 临时 SQLite，标准库 urllib）。
2b. **磁盘实测：`python scripts/storage_check.py` → 全部通过**（真实 uvicorn 服务，
   正常停服计量：补记前 86,016 B → 补记后 397,312 B，增长 304.0 KiB；
   撤销+换人登记+重启后按版号查询逐字段一致）。
3. **真实 HTTP 服务**：以 Dockerfile 中相同的 uvicorn 命令后台启动
   （`QUILT_DB_PATH=/tmp/quilt-live/quilt.db`），`/api/health`、`/`（200 状态页）、
   `/docs`、`/openapi.json` 均 200；对其运行 `scripts/selfcheck.py --base-url
   http://127.0.0.1:8000` → **32/32 通过**；增量缝端点 live 冒烟通过。
4. **演示清单最优解**经服务返回并由独立暴力程序复核：总长 12.0、拆 S3/S8/S10、
   分班 `{P1,P2,P3}` / `{P4..P8}`，两边在剩余缝上均连通、署名与片数约束全部满足。
5. **返工故事实测**（4 片链）：首版拆 S3（总长 2）；登记 S3 + 清单外 S2 后重排判不可行，
   响应正确给出 2 条实拆记录、标出清单外 S2、最小恢复为 S3（恢复后新清单待拆总长 0）；
   撤销 S3 登记后重排恢复可行且待拆为空——与现场「按剩余缝重排」的预期完全一致。
6. Compose 文件经 PyYAML 解析与结构断言（端口、`QUILT_DB_PATH`、`./data` 卷、build、
   selfcheck profile）通过；全部 Python 源码 `compileall` 通过。

### 余项 / 已知限制

- **未在本机实际 `docker compose build/up`**：沙箱无 Docker/Podman 且无 root 安装；
  容器路径已用等价 uvicorn 运行方式验证，Dockerfile/compose 为标准写法，
  首次在有 Docker 的环境执行 `docker compose up --build` 即可（构建期需访问 PyPI 拉取锁定版本依赖）。
- 界面以 `/docs` Swagger 为操作入口（任务指定），根路径仅提供导航页；未另做可视化拖拽前端。
- 长度按同一数值单位处理（如厘米），未做单位换算；布片等大这一前提用于片数公平性，
  目标函数只优化缝长。
- 实拆登记按「一道缝当前是否已拆」建模（`(清单,缝)` 唯一）；重复登记幂等，
  更正用 DELETE 撤销登记。若未来需要完整的「拆-恢复-再拆」审计流水，可再加事件表。
- 求解器上限 16 片为题目约束；若放宽到更大规模需换用带连通性约束的最小割/组合优化。
