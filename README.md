# 链路代价分批调整离线预检 / 检修放行

本服务包含两个相互独立的能力：

1. **链路代价分批调整离线环路预检**（原有能力，见下文“一、环路预检”）。
2. **机房检修放行**（本次新增，见下文“二、检修放行”）：两组检修人员可能同时
   停用不同链路，服务预先持有固定双向拓扑、管理网入口与必须保通的设备，值班员
   凭申请号提交拟停用链路；服务把本次申请与所有未结单许可涉及的链路合并视为
   断开，入口仍能到达全部保通设备才发许可，许可持久化、并发安全。

---

## 二、检修放行

### 固定配置（不随接口提交）

固定拓扑、管理网入口与保通设备在 `config/topology.json` 中预先配置，服务启动
时加载并校验（配置非法则启动失败），可用环境变量 `MAINT_TOPOLOGY_FILE` 覆盖。
内置拓扑（全部链路双向）：

```text
        E (管理网入口)
       / \
     A1---A2        接入交换机，全互联
    /|\  /|\
  C1 C3 D C3 C2    C1/C3 双归属，C2 单归属（用于演示必拒），D 非保通
   \_______/
```

- 入口：`E`；保通设备：`C1`、`C2`、`C3`。
- `GET /maintenance/topology` 可随时回显当前固定配置。

### 放行规则

1. 值班员提交**申请号 + 拟停用链路**（`POST /maintenance/applications`）。
2. 服务把**本次拟停链路**与**全部未结单（approved）许可占用的链路**取并集，
   一并视为断开，从入口做 BFS：全部保通设备仍可达才发许可（`approved`）。
3. 会断网的申请返回 `rejected`，并在 `unreachable_devices` 中列出将失联的
   保通设备；**被拒申请不落库，不影响现有许可**。
4. 并发申请在 SQLite 写事务（`BEGIN IMMEDIATE`）+ 进程内锁内串行评估，
   “评估通过 → 落盘”在同一事务内，只有保存成功才回复获批 / 结单；写入失败
   事务回滚，原状态保持不变。
5. 检修完成按申请号结单（`POST /maintenance/applications/{id}/close`），
   **只解除本许可对链路的占用**；其它许可占用的链路继续按断开计算。
6. 幂等与冲突：
   - 已发许可的申请用**原号 + 原链路**重试，返回当前状态（不重复占用）；
     结单后重试回显 `closed`，不会重新占用。
   - 同号**换链路**一律 `409 Conflict`，结单后换链路同样冲突。
   - 结单接口幂等；对不存在的申请号结单返回 `404`。
7. 许可存于 SQLite（默认 `data/maintenance.db`，可用 `MAINT_DB_PATH` 覆盖），
   WAL 模式 + `synchronous=FULL`；Docker Compose 用命名卷持久化，**重启 /
   重建容器后已保存状态仍可查回**。

### 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/maintenance/topology` | 回显固定拓扑、入口、保通设备 |
| POST | `/maintenance/applications` | 提交申请（获批 / 拒绝 / 幂等回显 / 409 冲突） |
| GET | `/maintenance/applications` | 列出已保存申请，可按 `status=approved/closed` 过滤 |
| GET | `/maintenance/applications/{id}` | 按申请号查询当前状态 |
| POST | `/maintenance/applications/{id}/close` | 按申请号结单 |

提交示例：

```json
{
  "application_id": "WO-DEMO-01",
  "links": [{"a": "A1", "b": "C3"}]
}
```

获批响应（`considered_applications` 列出本次判定中一并视为断开的全部未结单申请）：

```json
{
  "application_id": "WO-DEMO-01",
  "status": "approved",
  "links": [["A1", "C3"]],
  "unreachable_devices": [],
  "considered_applications": ["WO-DEMO-01"],
  "message": "已发许可：……",
  "created_at": "2026-11-20T10:22:50+00:00",
  "closed_at": null
}
```

拒绝响应（不落库）：

```json
{
  "application_id": "WO-DEMO-03",
  "status": "rejected",
  "links": [["A2", "C2"]],
  "unreachable_devices": ["C2"],
  "considered_applications": ["WO-DEMO-03"],
  "message": "拒绝：……保通设备 ['C2'] 将与管理网入口 E 失联……",
  "created_at": null,
  "closed_at": null
}
```

`examples/maintenance/` 下提供可直接在 `/docs` 提交的示例（文件名即场景，
JSON 内 `_expected_status` 标注预期结果，接口自动忽略该字段）。

### 持久化与并发的实现要点

- 无向链路统一规范化为排序端点元组，反向书写（`A1-C3` 与 `C3-A1`）等价。
- 连通性为无向图 BFS，复杂度 `O(V+E)`；每次申请只做一次 BFS。
- SQLite 单库单表，申请号为主键；写事务先抢库级写锁再评估，多 worker /
  多进程下申请天然串行，杜绝“两份各自安全、同时生效断网”的许可并存。

---

## 一、环路预检

机房分批调整链路代价前的**离线环路预检服务**。提交连通路由拓扑、每条双向
链路的新旧两版正整数代价、目标路由器和覆盖全部路由器的分批计划，服务按
两版代价分别计算到目标的最短路径下一跳（等价路径的所有下一跳都可能被选
中），逐批判断错峰切换过程中是否可能出现转发环路。

### 判环模型

对每一批 `k`，切换期间各路由器的可用出边为：

| 路由器所属 | 切换期间可用出边 |
| --- | --- |
| 早于第 `k` 批 | 仅新版下一跳（前一批已全部生效） |
| 晚于第 `k` 批 | 仅旧版下一跳 |
| 第 `k` 批（本批） | **旧版 ∪ 新版**下一跳（设备可按任意顺序切换） |

在该并集转发图中：

- **存在有向环** ⇒ 存在一种错峰切换顺序与下一跳选择使流量兜圈，本批危险；
  环上仅新版可达的出边对应的本批设备，即为构造该环所需的“已切换设备”。
- **不存在有向环** ⇒ 本批切换的任意中间状态（任意已切换子集、任意等价
  下一跳选择）都不可能成环。

该等价关系由随机小拓扑暴力枚举（枚举全部切换子集 × 全部下一跳组合）
回归测试守护，见 `tests/test_api.py::test_union_lemma_against_bruteforce`。

下一跳由 Dijkstra 最短距离推导：无向边 `(u, v, w)` 上，`v` 是 `u` 的下一跳
当且仅当 `dist(u) == w + dist(v)`，等号成立的邻居全部纳入等价下一跳集合。

## 目录结构

```
app/
  main.py              FastAPI 入口（/、/health、/precheck、/maintenance/*、/docs）
  core.py              Dijkstra、下一跳集合、并集图与三色 DFS 找环
  models.py            预检请求/响应模型与输入校验
  maintenance/
    topology.py        固定拓扑加载、校验与 BFS 连通性
    store.py           SQLite 许可存储（BEGIN IMMEDIATE 事务、WAL 持久化）
    service.py         放行评估、幂等 / 冲突 / 结单业务规则与服务单例
    models.py          检修请求 / 响应模型
    router.py          /maintenance/* 路由
config/
  topology.json        预先配置的固定双向拓扑、入口与保通设备
tests/                 pytest 自测（环路预检 + 检修放行，含并发与重启持久化）
examples/              可直接提交的示例请求（precheck/ 与 maintenance/）
Dockerfile
docker-compose.yml     命名卷 maintenance-data 持久化 /srv/data
requirements.txt
```

## 启动（Docker Compose）

```bash
docker compose up --build
```

- 交互式文档：<http://localhost:8000/docs> （在 `/docs` 的各接口上
  "Try it out" 提交；检修接口标签为“检修放行”）
- 健康检查：`GET http://localhost:8000/health`
- 许可数据库位于容器内 `/srv/data/maintenance.db`，由命名卷
  `maintenance-data` 持久化；`docker compose down`（不加 `-v`）后再
  `up`，已保存的许可与结单状态仍在。

无 Docker 时本地运行：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 预检请求格式

```json
{
  "target": "T",
  "links": [
    {"a": "T", "b": "A", "old_cost": 10, "new_cost": 30},
    {"a": "T", "b": "B", "old_cost": 20, "new_cost": 20},
    {"a": "A", "b": "B", "old_cost": 1, "new_cost": 1}
  ],
  "batches": [["A", "B", "T"]]
}
```

约束（违反返回 HTTP 422）：

- 代价为正整数；不允许自环、重复链路；拓扑必须连通。
- 分批计划覆盖所有路由器且不重不漏；单批最多 **50** 台；不允许空批次。
- 批次顺序即切换顺序，前一批全部生效后才进入下一批。

## 预检响应

安全：

```json
{"status": "pass", "target": "T", "batches_total": 3, "batches_checked": 3,
 "old_next_hops": {...}, "new_next_hops": {...}, "danger": null}
```

危险（首个危险批次）：

```json
{
  "status": "danger",
  "batches_checked": 1,
  "danger": {
    "batch_index": 1,
    "switched_devices": ["A"],
    "cycle_routers": ["A", "B", "A"],
    "forwarding_cycle": [
      {"router": "A", "next_hop": "B", "via": "new"},
      {"router": "B", "next_hop": "A", "via": "old"}
    ]
  }
}
```

`via` 标出该跳取自哪一版下一跳：`old` / `new` / `both`。

## 自测

```bash
pip install -r requirements.txt pytest httpx
python -m pytest -q
```

覆盖：

- 环路预检（`tests/test_api.py`，11 项）：同批错峰成环、等价路径并集成环、
  安全多批次、第二批才成环、输入校验、断链拒绝、单路由器拓扑、结果确定性，
  以及 40 组随机拓扑的并集判环 vs 全状态暴力枚举对照。
- 检修放行（`tests/test_maintenance.py`，18 项）：单申请获批、非保通设备
  失联仍可批、保通设备失联被拒并列设备、许可叠加判定、结单只解除本许可
  占用、同号幂等 / 换链路 409（含结单后）、结单幂等与 404、多线程并发
  （各自安全同时生效断网只批一个、同号并发只落一条、8 线程压力不变量）、
  输入校验、空链路申请、**重启后状态查回与叠加复算**、模拟落盘失败保持
  原状态、列表过滤与链路规范化、示例文件与固定拓扑一致性。

## 复杂度

- 环路预检：每批构造并集图 `O(V+E)` 后做一次 `O(V+E)` 的确定性找环，共
  `B` 批；两次 Dijkstra 为 `O((V+E) log V)`。整体约
  `O((V+E) log V + B(V+E))`。
- 检修放行：每次申请一次 BFS `O(V+E)`，外加一次未结单许可链路汇总
  `O(已保存许可数 × 平均链路数)`；存储侧写事务为 SQLite 行级锁串行。
