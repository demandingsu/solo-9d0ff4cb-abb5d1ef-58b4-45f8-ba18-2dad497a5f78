# 排练调度 API（Rehearsal Scheduler）

剧团只有一名服装助理。本服务根据舞台提示（cue）的预定秒数与各次换装（试穿）的
整秒时长，算出**总补时最少**的安排：在最多三个提示前加整秒补时（每处上限可单独
配置，最大 20 秒），补时顺延该提示及其后所有提示；返回每次换装在统一时间轴上的
起止秒，保证助理的工作区间互不重叠且都在返场提示之前完成。排不出时给出原因。

## 规则与建模

- 提示 `cue`：预定秒数 `scheduled_second`（非负整数）+ 该提示前补时上限
  `extra_cap`（0–20 的整数，0 表示该提示前不可补时）。
- 补时：最多选 **3 个**提示，每个加 **0..cap 的整秒**。提示 k 前加 x 秒后，
  提示 k 及之后每个提示的时间点都后移 x 秒（累计）。
- 换装 `change`（最多 6 条）：登记离台提示号 `exit_cue`、返场提示号
  `return_cue`（return > exit）、试穿时长 `duration_seconds`（正整数秒）。
- 助理在 `exit_cue` 的调整后时间点开始该次换装，必须在 `return_cue` 的调整后
  时间点之前完成；同一时刻只能做一次换装，因此各换装区间 `[start, end)`
  互不重叠。助理可按任意顺序服务各次换装（每个换装不早于其离台点开始）。
- 优化目标：总补时秒数最少；同总量下确定性平局裁决（补时点更少优先，再按
  提示号/补时向量字典序）。
- 排程期间允许继续 PATCH 试穿时长：数据带版本号，任务结果发出前若版本已变，
  自动按最新数据重算；结果发出之后数据再变，GET 会把该任务标记为 `stale`
  并提示重新排程。

## 实测轮次（联排中段重走，沿用前段换装实测）

一份**有解（`feasible`）排程**保存了当时的整套提示与换装快照；可在其下添加
多个**实测轮次**（轮号在该排程内从 1 递增），各轮都使用这份排程保存的提示和
换装，不随全局提示/换装后来的增删改而变化。

- **首轮全测**：第 1 轮的每一次换装都由首轮负责实测，建轮时全部为 `待测`。
- **从任一轮选提示开新轮**：`POST /api/schedules/{id}/rounds` 传
  `source_round_no`（选中的轮次）与 `start_cue`（从中选的起点提示号，省略时
  沿用选中轮起点）。即使选中轮的实测未报齐也能开新轮，没有完整性门槛。
- **中段分类**（对排程快照中的每次换装）：
  - `return_cue >= start_cue`（返场在起点或之后）：归新轮**重测**，测量记录
    落在新轮自己的项上；若同时 `exit_cue < start_cue`（离台在起点前），该项
    返回 `exit_before_start=true` 与 `exit_marker` 文案，**明确标出离台提示号**
    （结构化字段 `exit_cue` 也在）。
  - 其余换装（`return_cue < start_cue`）：新轮不负责，**沿用选中轮次里的测量
    轮号**。沿用项以根测量项引用存储，查询时实时解析到真正出秒数的轮次；
    原轮之后补报，所有沿用它的轮次（含跨轮传递沿用）立刻可查到。
- **填报规则**：`PUT .../rounds/{round_no}/measurements/{change_no}`，体
  `{"seconds": <整秒>}`，按（轮号, 换装号）填报；只收该轮负责测的项目，对沿用
  项填报返回 409 并提示应去哪个轮补报。首次填报后固化：**相同秒数重报返回
  原记录**（响应 `replayed=true`），**秒数不同返回 409 退回**且原记录不变。
- **查询**：`GET .../rounds/{round_no}` 返回每次换装的 `measurement_round_no`
  （测量轮次）、`seconds`（未报为 `null`）、`status`/`status_text`
  （`pending`/`待测`、`measured`/`已实测`）、是否本轮负责、是否沿用、离台
  标注，以及与排程计划时长的对照 `planned_seconds`。`GET .../rounds` 与
  `GET /api/rounds` 给轮次与负责/已报/待测计数。
- **持久化**：轮次与测量项在 SQLite 新表 `measure_rounds` / `measure_items`
  中，随命名卷 `rehearsal-data` 保存；`docker compose restart` 或重建容器后
  仍可查询与补报（建表为 `CREATE TABLE IF NOT EXISTS`，旧库自动升级）。

手动试跑（先 `docker compose up --build`，或本地起 uvicorn）：

```bash
scripts/rounds_demo.sh                # 默认 http://127.0.0.1:8000
# 完整演示：6 提示 4 换装的有解排程 → 首轮留 A 待测 → 从第1轮提示4开第2轮
# （分类+离台标注）→ 第2轮重测 → 沿用项填报 409 / 同秒重报 / 异秒退回
# → 旧轮补报 A=7s 传播到第2、3轮 → 从第2轮提示5开第3轮验证传递沿用
```

也可直接打开 `http://localhost:8000/docs`，在 `rounds` 标签分组下按脚本输出的
排程号/轮号/换装号用 “Try it out” 手工走一遍中段重走与旧轮补报。

## 技术栈

- FastAPI + Pydantic v2，SQLite（WAL 模式，单文件，位于 `/data/rehearsal.db`）
- 后台单 worker 线程串行处理排程任务（`pending → running → feasible/infeasible`）
- 穷举搜索：按“补时点数 1..3、总补时 1..N”有序枚举所有有界整秒组合，并枚举
  最多 6! 种助理服务顺序；找到可行解后对更大总量剪枝，保证返回全局最小总补时。
  单元测试中带独立的暴力参照实现交叉验证。

## 启动（Docker Compose）

```bash
docker compose up --build
# API:      http://localhost:8000
# Swagger:  http://localhost:8000/docs   （可直接在页面上演示全部接口）
# ReDoc:    http://localhost:8000/redoc
```

数据保存在命名卷 `rehearsal-data` 中。想演示“排程进行中改时长”，可把
`docker-compose.yml` 里的 `REHEARSAL_JOB_DELAY` 调大（例如 `"1"`，单位秒），
它会给每个排程任务加人工延迟，生产保持 `0`。

## 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| PUT | `/api/cues` | 整套替换提示（提示号按顺序 1..n），含 0–20 上限校验 |
| GET | `/api/cues` | 查看提示 |
| POST | `/api/changes` | 登记换装（最多 6 条，校验提示号与 return>exit） |
| GET | `/api/changes` | 查看换装 |
| PATCH | `/api/changes/{id}` | 更新试穿时长（整秒），排程期间照常可用 |
| DELETE | `/api/changes/{id}` | 删除换装 |
| POST | `/api/schedules` | 提交排程（202，返回任务 id，后台计算） |
| GET | `/api/schedules/{id}` | 取排程结果与 `stale`/重排提示 |
| GET | `/api/schedules` | 任务列表 |
| GET | `/api/rounds` | 全部排程下的实测轮次列表与进度计数 |
| GET | `/api/schedules/{id}/rounds` | 某份排程的实测轮次列表 |
| POST | `/api/schedules/{id}/rounds` | 给有解排程加一轮（首轮全测；其后 `source_round_no`+`start_cue` 开新轮） |
| GET | `/api/schedules/{id}/rounds/{round_no}` | 凭轮号查每次换装的测量轮次/秒数（未报标待测、离台标注） |
| PUT | `/api/schedules/{id}/rounds/{round_no}/measurements/{change_no}` | 按轮号+换装号填报实测整秒（同秒重报返回原记录，异秒 409 退回） |

排程结果字段：

- `total_extra`：总补时秒数；`extras`：每个补时点（提示号 + 秒数）
- `timeline`：每个提示的预定秒、补时秒、调整后秒
- `assignments`：每次换装的 `start_second` / `end_second`（统一时间轴，互不重叠）
- `permutation`：助理服务顺序（换装 id 序列）
- `status=infeasible` 时 `reasons` 给出排不出的中文说明

## 本地开发与测试（无 Docker 时）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
REHEARSAL_DB=/tmp/rehearsal.db pytest
```

手动实测脚本（先 `docker compose up`，或本地起 uvicorn）：

```bash
scripts/demo.sh overlap   # 两次换装撞时 → 最小补时与不重叠起止秒
scripts/demo.sh update    # 排程进行中 PATCH 时长 → 按新时长出结果（需 JOB_DELAY>0）
scripts/demo.sh stale     # 结果发出后改时长 → stale 标记 + 重新排程
scripts/rounds_demo.sh    # 实测轮次：中段重走分类/离台标注、旧轮补报传播、幂等与退回、跨轮沿用
```

## 目录

```
app/
  main.py        FastAPI 路由与校验（含实测轮次路由）
  scheduler.py   补时/换装调度核心（穷举 + 剪枝）
  rounds.py      实测轮次业务层：建轮分类、根测量沿用链、填报幂等/退回、视图解析
  worker.py      后台排程 worker，发出前版本复查
  database.py    SQLite 建表、版本号、CRUD（含 measure_rounds/measure_items）
  models.py       Pydantic 模型与常量
tests/           30 个测试（调度器暴力参照、并发更新端到端、实测轮次全规则端到端）
scripts/demo.sh        三类规定场景的手动实测脚本
scripts/rounds_demo.sh 中段重走 + 旧轮补报的实测轮次手动试跑脚本
```

## 已知约束 / 余项

- Compose 以单进程单 worker 线程运行；若横向扩多进程，需把任务领取改成
  行级锁/队列（当前多进程会重复领取同一任务）。实测轮次写路径同样依赖进程内
  写锁与单 SQLite 文件，多进程部署时需一并改为带认领的事务。
- 搜索规模受“最多 3 个补时点、最多 6 次换装（720 个顺序）”约束，常规规模
  毫秒级；提示/换装上限放宽后需要改为约束规划求解器。
- 时间均为相对开场的整数秒轴，不处理时钟时区问题。
- 实测秒数目前只用于轮次记录与跨轮沿用查询，**尚未**把实测时长回灌调度器
  自动重排；实测记录按需求只允许首次填报、同秒重报返回原记录、异秒退回，
  如需勘误/改测流程，需要另加带权限的更正接口。
- 轮次挂在排程快照上：之后全局提示/换装被替换或删除不影响历史轮次；但同一
  排程快照内的换装号即当时的 `changes.id`，跨排程不保证连续。
