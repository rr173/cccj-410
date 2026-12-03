# 小型公园灌溉试验 · 估算、结算与检修隔离服务

只用**模拟水表**和**模拟管网/阀门**。服务分两部分：

1. 估算与结算：管理员给出分区上限、整数读数和每条记录覆盖的地块列表，
   公开每块地在所有合法赋值中的最小/最大用水量，并按账单组完成结算与更正。
2. 检修隔离：登记带阀门的有向管网和若干套可能阀位，在不确定真实阀位的前提下，
   生成带读位分支的逐步切换方案，供水不中断地隔离检修节点并签发检修许可。

运行环境：**Python 3.11，仅标准库**（自带二阶段单纯形求解器、LP 分支定界、
Dinic 最大流与信念态搜索，没有第三方依赖）。

## 快速开始

```bash
# 同时启动付款端模拟器（:8091）和服务（:8090），检修状态落盘到 data/maintenance.json
python3 -m irrigation.app --maintenance-state data/maintenance.json

# 或分开运行：服务通过 HTTP 网关访问模拟付款端
python3 -m irrigation.app --sim-only
python3 -m irrigation.app --service-only --payment-url http://127.0.0.1:8091 \
    --maintenance-state data/maintenance.json

# 结算演示（甲+乙=4，乙+丙=4，三块上限均为 4）
python3 scripts/demo.py

# 检修隔离演示（读位分支、预算拒绝、需求受理、重启续办、许可交还）
python3 scripts/demo_maintenance.py

# 测试（65 个：原结算 31 个 + 检修服务 30 个 + 检修 HTTP 4 个）
python3 -m unittest discover -s tests -v
```

## 数据模型

| 概念 | 含义 |
| --- | --- |
| 窗口 window | 一次读表活动。最多 12 块地，每块上限 ≤ 50 |
| 记录 record | `(地块列表, 整数读数 k)`；列表内各地块用水量之和等于 k |
| 账单组 group | 计费方任选的地块集合，可为窗口的任意非空子集，各组可相交、独立计费 |

每块地每窗有独立的整数上限；所有用水量为**非负整数**。没有落到任何记录里的地块只能被
推定在 `0..cap` 内自由取值——服务如实报告它的最小/最大。

## 结算规则（服务强制执行）

1. **唯一合计**：只有当一个账单组的合计在**所有**合法赋值中完全一样时，才允许出账。
   多解时拒绝出账并返回 `ambiguous_total` 及 `min`/`max`。
2. **无解则整窗不结算**：只要任一记录无解（读数超过上限、相互矛盾、含窗口外地块等），
   该窗口不结算、不调整任何组；已经出账的组暂停并给出原因。
3. **账单冻结**：账单一旦送交付款端，金额永不改变。更正读数后，按
   `新唯一合计 − 付款端已确认成功到账净额` 生成增减项。
4. **不猜在途付款**：某组存在结果未知的付款（待定、确认丢失、网关失败）时，
   **不会再向该组发送任何当窗差额**，也不会把未知付款计入净额；其他组照常推进。
5. **迟到的回复**：付款端之后明确回传“成功”→ 计入净额并补差额；明确回传“未执行”→
   净额不变，按正确合计重新发送。两种结果恰好对应题面的“送减 1”与“送 3”。
6. **避免重发风暴**：付款端明确拒绝同一金额后，只有显式 `reconcile` 才会重发；
   自动事件（付款端回调、轮询）不会无限重试。

## 求解器（为什么不能枚举）

12 块地 × 上限 50 ⇒ 最多 \(51^{12} \approx 7.4\times10^{20}\) 个完整赋值，
普通机器无法枚举。做法是：

* 把记录当作线性等式（系数为 0/1），加上边界 `0 ≤ x_i ≤ cap_i`，用自带的单纯形求 LP 松弛；
* 在 LP 最优点上对分数地块做分支定界（LP-based branch & bound），并用等式区间传播收紧边界；
* **每个候选整数解都用全部原始记录逐条复核**后才接受——浮点数值误差不会被当成结论；
* 若预算耗尽（默认每次查询 10 秒 / 50 万节点），服务报告 `undecided` 而不是猜测。

求解器已在小规模窗口上与**穷举**逐点比对（见 `tests/test_service.py` 的
`BruteSolverTests`），包括 “LP 可行但整数无解”（`a+b=1, b+c=1, a+c=1`）这种必须真正
分支的情形。典型 12 块地实例单次查询远低于 1 秒；极端稠密实例可能数秒。

## HTTP API

### 结算服务（默认 `127.0.0.1:8090`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/windows` | 建窗：`{"id","plots":[{"id","cap"}],"records":[{"plots","reading"}]}` |
| GET | `/windows` | 列出窗口 |
| GET | `/windows/<wid>` | 窗口状态（`ok` / `infeasible` / `undecided`）|
| POST | `/windows/<wid>/records` | 更正：`records` 整体替换，或 `add` / `delete` 增量修改 |
| GET | `/windows/<wid>/bounds` | 每块地 `min`/`max`（不可判定时为 `null` 并附 `note`）|
| POST | `/windows/<wid>/bills` | 出账：`{"group":["甲","乙"]}` |
| GET | `/windows/<wid>/ledger` | 各组账单、付款流水、暂停原因 |
| GET | `/windows/<wid>/groups/<csv>` | 单组状态，例如 `/groups/甲,乙` |
| POST | `/reconcile` | 推进可重试的组（唯一会重发被拒金额的入口）|
| POST | `/poll` | 主动向付款端查询未决付款状态 |

### 付款端模拟器（默认 `127.0.0.1:8091`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/pay` | 收款请求 |
| GET | `/payments/<id>` / `/payments` | 查询明确到账 / 未执行 / 待定 |
| POST | `/sim/pause` | 暂停：后续请求排队且一律返回 `pending` |
| POST | `/sim/restart` | 重启：排队的请求立即执行并回调 |
| POST | `/sim/resolve` | 明确裁定某笔为 `received` 或 `not_executed` |
| POST | `/sim/outcome` | 设置新请求的默认结果 |
| POST | `/sim/schedule` | 只影响下一笔请求的结果（含 `lost`：永远待定）|

## 检修隔离服务（模拟管网与阀门）

### 数据模型与规模上限

| 概念 | 含义 |
| --- | --- |
| 节点 node | 水源、需供水地块或中间节点；最多 **24** 个 |
| 管路 pipe | 有向、正整数容量；最多 **48** 段，可并行 |
| 水源 source | 带供给上限；上限为 0 的水源不具备供给能力 |
| 需求 demand | 节点的最低用水量（非负整数） |
| 阀门 valve | 装在某段管路上，关闭即该管从流图与可达图中移除；最多 **12** 只，其中可远控至多 **8** 只 |
| 可能阀位 configuration | 覆盖全部阀门的一套完整开/关标记；登记时给 **1..16** 套，模拟器私下选定一套为真实状态 |

阀门各带两个布尔属性：`remote`（能否远程切换）、`readable`（能否现场读位），
两者相互独立。登记报文里可传 `actual_configuration` 固定真实状态（测试用）；
不传则由模拟器私下随机抽取，任何对外查询都不返回该字段。

### 两个核心判定（对任一固定阀位）

1. **供水可行**：同一份整数流量同时满足守恒、水源上限、管容与全部最低需求。
   建超源/超汇跑 Dinic 最大流，最大流等于需求合计才可行；整数容量保证流为整数，
   分流与汇流自然成立。
2. **检修隔离**：从所有仍有供给能力的水源，沿**开通的有向管路**做纯图可达。
   即使某条开通管路在流量分配里没有任何流量，仍然算相连，必须切断。

### 不确定性与方案语义

服务只持有两份知识：

* **信念集 belief**：与历次读位结果一致的可能阀位集合；
* **覆盖层 overlay**：已被成功远程切换物理确定的阀位（对所有可能世界同时生效）。

方案是一棵 AND-OR 树：**切换**节点只有一个子节点（同一动作作用于每个可能世界），
**读位**节点按 `open`/`closed` 两种实读结果各有一个子节点，**done** 节点只在
剩余的每个可能世界都同时满足供水可行与检修隔离时到达。规划器（信念态记忆化搜索）
强制：

* 每条可能发生的分支都在预算内（单次最多 6 次切换、3 次读位）；
* 从当前状态到每次切换之后，所有可能世界仍能供水；
* 读位只在可能世界对该阀读数不一致时才有用，否则不产生该动作；
* 找不到完整方案时返回 `no_plan`，**不改变任何阀位**。

### 工作流规则（服务强制执行）

* 值班员可整体替换最低用水量；只有**当前所有可能阀位**仍能满足新需求才受理。
  受理后未完成的旧方案立即失效，但已执行的切换（overlay）与读位（观测、belief）
  保留，供后续重新制订方案。
* 每站点同一时间只执行一份方案或持有一份许可；持证期间拒绝新方案与需求变更。
* `advance` 执行方案当前步骤：读位由模拟器按真实阀位返回并收缩信念集；切换成功后
  阀位物理确定。重复提交同一步（相同动作或相同幂等键）返回上次结果，**绝不前进**。
  失效方案不能执行，也不会改变阀位或签发许可。
* 走到方案终点时，服务对每个剩余可能世界复核供水与隔离，全部通过才签发许可。
  交还许可后才能再执行切换。
* 所有检修状态在每次变更后原子写入 JSON（临时文件 + `os.replace`）。进程重启后从
  原步骤或持证状态继续，真实阀位、覆盖层与已获观测完整保留。估算/结算侧保持原有
  内存行为不变。

### 检修 HTTP API（默认 `127.0.0.1:8090`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/networks` | 登记管网：节点、水源、需求、管路、阀门、可能阀位 |
| GET | `/networks` | 列出管网 |
| GET | `/networks/<nid>` | 管网状态：信念集、已知阀位、观测、当前方案与许可 |
| POST | `/networks/<nid>/demands` | `{"demands":[{"id","demand"}]}` 整体替换需求 |
| POST | `/networks/<nid>/plans` | `{"target","switch_budget","read_budget"}` 制订方案 |
| GET | `/networks/<nid>/plan` | 方案全文（含带节点 id 的步骤树、已执行步骤） |
| POST | `/networks/<nid>/plan/advance` | `{"step":{...},"idempotency_key"?}` 执行当前步骤 |
| GET | `/networks/<nid>/permit` | 查看持有的检修许可 |
| POST | `/networks/<nid>/permit/return` | 交还许可 |

### 本地可复跑调用示例

```bash
python3 -m irrigation.app --maintenance-state data/maintenance.json &

# 1) 登记：4 节点、6 段管路、4 只阀、2 套可能阀位（真实状态由模拟器私选）
curl -s -X POST http://127.0.0.1:8090/networks -H 'Content-Type: application/json' -d '{
  "id": "park-demo",
  "nodes": ["S", "X", "M", "D"],
  "sources": [{"id": "S", "supply": 10}],
  "demands": [{"id": "D", "demand": 2}],
  "pipes": [
    {"id": "p0", "from": "S", "to": "X", "capacity": 10},
    {"id": "p1", "from": "X", "to": "D", "capacity": 10},
    {"id": "pA", "from": "X", "to": "M", "capacity": 5, "valve": "rA"},
    {"id": "pB", "from": "X", "to": "M", "capacity": 5, "valve": "rB"},
    {"id": "vAp", "from": "M", "to": "D", "capacity": 5, "valve": "vA"},
    {"id": "vBp", "from": "M", "to": "D", "capacity": 5, "valve": "vB"}],
  "valves": [
    {"id": "rA", "pipe": "pA", "remote": true, "readable": true},
    {"id": "rB", "pipe": "pB", "remote": true, "readable": true},
    {"id": "vA", "pipe": "vAp", "remote": false, "readable": true},
    {"id": "vB", "pipe": "vBp", "remote": false, "readable": true}],
  "configurations": [
    {"id": "world-A", "positions": {"rA": "open", "rB": "closed",
                                    "vA": "closed", "vB": "open"}},
    {"id": "world-B", "positions": {"rA": "closed", "rB": "open",
                                    "vA": "open", "vB": "closed"}}]}'

# 2) 预算不足：返回 409 no_plan，阀位不变
curl -s -X POST http://127.0.0.1:8090/networks/park-demo/plans \
  -H 'Content-Type: application/json' \
  -d '{"target": "M", "switch_budget": 1, "read_budget": 0}'

# 3) 合法预算：返回带读位分支的方案树
curl -s -X POST http://127.0.0.1:8090/networks/park-demo/plans \
  -H 'Content-Type: application/json' \
  -d '{"target": "M", "switch_budget": 1, "read_budget": 1}'

# 4) 执行当前读位步骤（幂等键可重复提交）
curl -s -X POST http://127.0.0.1:8090/networks/park-demo/plan/advance \
  -H 'Content-Type: application/json' \
  -d '{"step": {"type": "read", "valve": "rA"}, "idempotency_key": "read-1"}'

# 5) 按上一步返回的 current_node 执行切换；终点响应自带 permit
curl -s -X POST http://127.0.0.1:8090/networks/park-demo/plan/advance \
  -H 'Content-Type: application/json' \
  -d '{"step": {"type": "switch", "valve": "rB", "position": "closed"}}'

# 6) 交还许可
curl -s -X POST http://127.0.0.1:8090/networks/park-demo/permit/return
```

完整脚本版（自动跟随读位分支、覆盖失败受理/需求变更/重启续办）：
`python3 scripts/demo_maintenance.py`。

## 代码结构

```
irrigation/
  lp.py             自带的稠密二阶段单纯形（仅标准库）
  solver.py         整数模型：区间传播、LP 松弛、分支定界、精确复核
  payment_sim.py    可暂停/重启/裁定/丢确认的付款端模拟器
  service.py        估算与结算状态机（窗口、账单组、增减项、暂停）
  network.py        有向管网登记校验、Dinic 最大流、开通管路可达性
  planner.py        信念态 AND-OR 搜索：带读位分支的完整切换方案
  maintenance.py    检修状态机：登记、需求受理、方案执行、许可、JSON 持久化
  web.py            http.server 路由（结算端、模拟器、检修端）
  app.py            命令行入口（--maintenance-state 指定检修状态文件）
scripts/demo.py             结算题面例子的一步一步演示
scripts/demo_maintenance.py 检修隔离的可复跑端到端演示
tests/                      65 个端到端、穷举比对与重启恢复测试
```

## 已知边界

* 付款端“确认丢失”后，服务会一直暂停该组；这是刻意的——在不知道真实付款前发送差额
  是绝对禁止的。需要人工/系统随后通过 `/sim/resolve` 或 `/poll` 得到明确结果。
* 求解器预算耗尽时窗口进入 `undecided`，此时不结算（宁可不结，也不猜测）。
* 检修规划器在极端实例上若触达搜索安全预算（20 万信念节点），返回
  `search_budget_exhausted` 而不是猜测；题目规模（16 套阀位、深度 ≤ 9）下正常实例
  远低于该预算。
* 持久化只覆盖检修侧：估算/结算仍是试验规模的内存账本；不做鉴权、多副本协调。
  检修状态文件为单进程原子写，不支持两个进程同时写同一文件。
