# 小型公园灌溉试验 · 估算、结算、检修隔离与模拟配水班次

只用**模拟水表**和**模拟管网/阀门**。服务分三部分：

1. 估算与结算：管理员给出分区上限、整数读数和每条记录覆盖的地块列表，
   公开每块地在所有合法赋值中的最小/最大用水量，并按账单组完成结算与更正。
2. 检修隔离：登记带阀门的有向管网和若干套可能阀位，在不确定真实阀位的前提下，
   生成带读位分支的逐步切换方案，供水不中断地隔离检修节点并签发检修许可。
3. 模拟配水班次：沿用已登记站点的管网拓扑开班，登记最多 16 个连续整数时段的
   逐时段水源/管路容量与最多 2 座蓄水池；提前受理最多 40 笔浇灌预约，
   逐班生成可执行、且为剩余预约留好后续安排的配水单，操作员领取、撤回、
   按编号确认执行；确认才记实际交付与池存并推进时段，全程落盘可重启续办。

运行环境：**Python 3.11，仅标准库**（自带二阶段单纯形求解器、LP 分支定界、
Dinic 最大流与信念态搜索，没有第三方依赖）。

## 快速开始

```bash
# 同时启动付款端模拟器（:8091）和服务（:8090），检修与配水状态分别落盘
python3 -m irrigation.app --maintenance-state data/maintenance.json \
    --dispatch-state data/dispatch.json

# 或分开运行：服务通过 HTTP 网关访问模拟付款端
python3 -m irrigation.app --sim-only
python3 -m irrigation.app --service-only --payment-url http://127.0.0.1:8091 \
    --maintenance-state data/maintenance.json \
    --dispatch-state data/dispatch.json

# 结算演示（甲+乙=4，乙+丙=4，三块上限均为 4）
python3 scripts/demo.py

# 检修隔离演示（读位分支、预算拒绝、需求受理、重启续办、许可交还）
python3 scripts/demo_maintenance.py

# 配水班次端到端验证（受理、班单四清单、接单/取消守卫、撤回、幂等回执、重启）
python3 scripts/demo_dispatch.py

# 测试（85 个：结算 31 （服务 27 + HTTP 4） + 检修 35 （服务 31 + HTTP 4）
#         + 配水 19 （服务 15 + HTTP 4））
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

## 模拟配水班次服务（多时段整数配水）

把已登记站点（`POST /networks` 注册的任意管网）的拓扑直接拿来开班：
节点、水源、有向管路的 id 与端点沿用该站点登记，阀门/可能阀位不参与配水
计算——某时段某段管路不可用，只需在开班登记里把该段该时段容量写成 0。

### 数据模型与规模上限

| 概念 | 含义 |
| --- | --- |
| 班次会话 session | 一次开班，绑定一个已登记站点 `network_id`；最多 **16** 个连续整数时段（标签如 `[1,2,3,4]`，也可用 `period_count`+`start_period`） |
| 时段容量 | 开班时为**每个时段**登记每个水源的供给上限 `source_caps` 与每段管路的可用容量 `pipe_caps`；均为非负整数，管路容量允许 **0**；容量以开班登记为准，之后不可改 |
| 蓄水池 reservoir | 至多 **2** 座，放在已登记节点上（节点不得重复）；登记池容 `capacity` 与开班存水 `initial`（`0 ≤ initial ≤ capacity`） |
| 预约 reservation | 至多 **40** 笔；指定收水节点 `node`、首末可收水时段 `first_period`/`last_period`（均含，且落在开班时段内）、正整数总量 `total`；可在窗口内分多次交付 |
| 班单 sheet | 操作员领取的下一班（当前未执行时段）配水单，编号 `sheet-NNNN`；固定列出逐水源取水量、逐管路输水量、逐预约交付量、各池期末存水 |
| 回执 receipt | 班单确认执行后生成，编号沿用班单 id；记录当班全部数额、逐条交付记录、期末池存与推进后的时段游标 |

供给、流量、交付与存水全部是**非负整数**（布尔值不计为整数）。
管网规模沿用检修侧上限：最多 24 节点、48 段管路、水源/管路均须在每班每时段
给出容量。

### 核心判定：时间扩展整数流

把每个时段复制成一层 `(节点, 时段)`：

* 水源供给是 `地面 → (水源节点, 时段)` 的容量边（容量=该时段供给上限）；
* 管路是同层 `(from, 时段) → (to, 时段)` 的容量边（容量=该时段管容）；
* 蓄水池的期末存水是 `(池节点, 时段) → (池节点, 下一时段)` 的跨层边
  （容量=池容）；首班开班存水是 `地面 → (池节点, 第 0 层)` 的**固定流量**；
  最后一班允许留水，用一条到地面的可选容量边表示；
* 每笔预约按其窗口连 `(收水节点, 时段) → 预约汇集点`，再由汇集点到地面的
  **固定总量边**保证恰好坏给足。

固定流量/固定总量用标准的**下界环流变换**（下界=上界）加超源/超汇，
仍由自带的 Dinic 最大流求解；整数容量保证整解。每次取出的分配还会用原始
规则（容量、窗口、逐节点水量守恒、池存上下界、预约合计）**逐条复核**后
才生成班单——与结算求解器“候选解必须复核”的做法一致。

### 工作流规则（服务强制执行）

1. **预约先过整体可行性**：新预约只有在“从当前时段起的剩余各班，连同所有
   有效（未取消、未给足）预约”能被同一份整数流同时履行时才确认，否则
   `409 reservation_infeasible`，不留任何记录。
2. **在手班单改变接单口径**：领取班单后该班数额固定、尚未实际入账；此时
   受理新预约，会把在手班单的本班交付视为承诺、并以其**期末存水**作为
   下一班的初始池存，再校验后续时段（含下一班）能否覆盖全部剩余义务。
   新预约不能挤进已固定的本班单。
3. **一班一张有效班单**：同一当前时段已有 `held` 班单时，再领取返回
   `409 sheet_already_held`（给出班单 id）。班单数额领取后不变；之后仍可
   接单或取消预约。
4. **取消与班单互斥**：取消一笔预约的未交付部分时，若在手班单计划向该
   预约送水（`deliveries[rid] > 0`），返回 `409 withdraw_sheet_required`
   并附 `sheet_id`/`planned_delivery`；必须先撤回班单。班单未确认前
   没有任何实际交付，撤回后再取消，已交付记录（若有历史回执）仍可查。
5. **撤回与确认**：`withdraw` 只对未执行班单有效；撤回后的编号再确认返回
   `409 sheet_withdrawn`，不能执行。`confirm` 是唯一记账点：追加逐笔交付
   记录、增加预约已交付量（给足则 `fulfilled`）、把各池存水更新为班单
   期末值、时段游标 +1，并生成/保存回执。
6. **幂等回执**：对同一张已执行班单重复 `confirm`，返回该单**原回执**
   （`idempotent: true`），绝不再次推进时段；已执行编号不能撤回。
7. **结束语义**：最后一班确认后会话 `completed`，池中允许留有未用完的水；
   此后不能再领取/接单。正常规划下所有未取消预约都已给足。
8. **并发与持久化**：每个会话服务一把 `RLock`，所有“校验+求解+变更+落盘”
   在同一临界区内完成，HTTP 并发请求按某一串行顺序生效；被拒绝的操作
   不改状态、不写文件。每次变更后原子写 `--dispatch-state` 指定的 JSON
   （临时文件 + `os.replace`）；重启后会话、在手班单、全部回执与编号完整
   恢复，可用原班单编号查询历史回执，并继续领取/执行/撤回。

### 配水 HTTP API（默认 `127.0.0.1:8090`）

主前缀 `/sessions`；`/shifts`、`/dispatch`、`/dispatch-sessions` 是等价
别名前缀。也可以在站点下开班：`POST /networks/<nid>/dispatch-sessions`
（自动绑定该站点），`GET /networks/<nid>/dispatch-sessions` 列出该站点的
会话。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/sessions` | 开班：`{id, network_id, periods` 或 `period_count`, `source_caps`, `pipe_caps`, `reservoirs}` |
| GET | `/sessions` | 列出全部会话摘要（可按 `?network_id=` 过滤；亦可用 `/networks/<nid>/dispatch-sessions`） |
| GET | `/sessions/<sid>` | 完整状态：登记容量、当前时段、各池当前存水、预约进度与交付流水、在手班单、全部班单与回执 |
| POST | `/sessions/<sid>/reservations` | 确认一笔预约（整体可行性通过才 201） |
| GET | `/sessions/<sid>/reservations/<rid>` | 单笔预约交付进度与逐条交付记录 |
| POST | `/sessions/<sid>/reservations/<rid>/cancel` | 取消该预约全部未交付部分（会冲撞上手表单时 409） |
| POST | `/sessions/<sid>/sheets/claim` | 领取下一班班单（201；响应同时在顶层和 `sheet` 字段给出班单） |
| GET | `/sessions/<sid>/sheets/held` | 当前在手班单（无则 `held_sheet: null`） |
| GET | `/sessions/<sid>/sheets/<sheet_id>` | 查询任意班单（含状态与回执） |
| POST | `/sessions/<sid>/sheets/<sheet_id>/confirm` | 按编号确认执行；重复提交返回原回执 |
| POST | `/sessions/<sid>/sheets/<sheet_id>/withdraw` | 撤回尚未执行的班单（重复撤回幂等） |
| GET | `/sessions/<sid>/receipts` | 全部已执行回执 |
| GET | `/sessions/<sid>/receipts/<sheet_id>` | 用原班单编号查历史执行回执（未执行/已撤回为 404） |

错误响应沿用 `{"error": {"code", "message", "details"?}}`，常见代码：
`unknown_network`(404)、`session_exists`(409)、`bad_periods`/`period_limit`、
`missing_capacity`/`bad_capacity`、`reservoir_limit`/`bad_reservoir`、
`reservation_limit`(409)、`bad_window`/`bad_total`、
`reservation_infeasible`(409)、`session_completed`(409)、
`sheet_already_held`(409)、`withdraw_sheet_required`(409)、
`sheet_withdrawn`(409)、`sheet_executed`(409)、`nothing_to_cancel`(409)、
`sheet_not_found`/`reservation_not_found`/`session_not_found`/
`receipt_not_found`(404)。

### 本地调用示例（curl）

先启动服务（配水状态写入 `data/dispatch.json`，重启后可续办）：

```bash
python3 -m irrigation.app \
    --maintenance-state data/maintenance.json \
    --dispatch-state data/dispatch.json
```

第 0 步先登记一个被配水班次沿用的站点（也可直接复用检修小节的 `park-demo`）：

```bash
curl -s -X POST http://127.0.0.1:8090/networks -H 'Content-Type: application/json' -d '{
  "id": "park",
  "nodes": ["S", "X", "D"],
  "sources": [{"id": "S", "supply": 10}],
  "demands": [],
  "pipes": [
    {"id": "p0", "from": "S", "to": "X", "capacity": 10},
    {"id": "p1", "from": "X", "to": "D", "capacity": 5}],
  "valves": [],
  "configurations": [{"id": "c1", "positions": {}}]}'
```

然后开班（3 个时段；p1(X→D) 每时段容量 5；X 池容 20、开班存水 4）：

```bash
# 1) 开班
curl -s -X POST http://127.0.0.1:8090/sessions -H 'Content-Type: application/json' -d '{
  "id": "shift-1", "network_id": "park", "periods": [1, 2, 3],
  "source_caps": {"1": {"S": 10}, "2": {"S": 10}, "3": {"S": 10}},
  "pipe_caps": {
    "1": {"p0": 10, "p1": 5},
    "2": {"p0": 10, "p1": 5},
    "3": {"p0": 10, "p1": 5}},
  "reservoirs": [{"node": "X", "capacity": 20, "initial": 4}]}'

# 2) 预约：D 节点，时段 1..3 内共 12（p1 每时段 5，三时段最多 15）
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/reservations \
  -H 'Content-Type: application/json' \
  -d '{"id": "R1", "node": "D", "first_period": 1, "last_period": 3, "total": 12}'

# 3) 领取当前班单：返回 intakes / flows / deliveries / end_storage
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/sheets/claim

# 4) 若班单 sheet-0001 给 R1 送了水，直接取消会被拒绝：
#    409 withdraw_sheet_required {"sheet_id":"sheet-0001","planned_delivery":...}
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/reservations/R1/cancel

# 5) 撤回班单 -> 取消预约（或保留预约后重新领取）
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/sheets/sheet-0001/withdraw
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/reservations/R1/cancel

# 6) 重新领取并按编号确认；重复确认返回同一张原回执
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/sheets/claim
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/sheets/sheet-0002/confirm
curl -s -X POST http://127.0.0.1:8090/sessions/shift-1/sheets/sheet-0002/confirm

# 7) 查询进度 / 当前时段与池存 / 在手班单 / 历史回执
curl -s http://127.0.0.1:8090/sessions/shift-1
curl -s http://127.0.0.1:8090/sessions/shift-1/reservations/R1
curl -s http://127.0.0.1:8090/sessions/shift-1/sheets/held
curl -s http://127.0.0.1:8090/sessions/shift-1/receipts/sheet-0002
```

带断言、覆盖“零供给时段靠池存、在手班单接单、取消守卫、撤回失效、
重启续办、并发幂等确认”的可运行验证示例：

```bash
python3 scripts/demo_dispatch.py        # 退出码 0 表示全部断言通过
python3 -m unittest tests.test_dispatch tests.test_dispatch_http -v
```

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
  dispatch.py       配水班次：开班校验、时间扩展整数流 planner、班单/回执
                    状态机、在手班单接单口径、取消守卫、JSON 持久化
  web.py            http.server 路由（结算端、模拟器、检修端、配水班次）
  app.py            命令行入口（--maintenance-state / --dispatch-state）
scripts/demo.py             结算题面例子的一步一步演示
scripts/demo_maintenance.py 检修隔离的可复跑端到端演示
scripts/demo_dispatch.py    配水班次的可复跑、带断言 HTTP 端到端验证
tests/                      85 个端到端、穷举比对、重启恢复、并发与配水测试
```

## 已知边界

* 付款端“确认丢失”后，服务会一直暂停该组；这是刻意的——在不知道真实付款前发送差额
  是绝对禁止的。需要人工/系统随后通过 `/sim/resolve` 或 `/poll` 得到明确结果。
* 求解器预算耗尽时窗口进入 `undecided`，此时不结算（宁可不结，也不猜测）。
* 检修规划器在极端实例上若触达搜索安全预算（20 万信念节点），返回
  `search_budget_exhausted` 而不是猜测；题目规模（16 套阀位、深度 ≤ 9）下正常实例
  远低于该预算。
* 持久化覆盖检修侧与配水班次侧：估算/结算仍是试验规模的内存账本；不做鉴权、多副本协调。
  检修状态文件与配水状态文件均为单进程原子写，不支持两个进程同时写同一文件。
* 配水班次只复用站点的**拓扑**（节点/水源/管路 id 与端点）；检修阀门的开闭与
  不确定阀位不进入配水模型，时段内管路不可用通过开班登记的零容量表达。
  开班后的时段容量、池容与预约窗口不可修改；要改排程请撤回未执行班单后重新领取。
* 配水 planner 是纯网络流（时间扩展 + 下界环流），规模上限 16 时段 × 24 节点 ×
  48 管路 × 40 预约，单次求解为毫秒级；若整数复核意外失败会按 `no_feasible_sheet`
  拒绝出单而不是交付未经验证的数额。
