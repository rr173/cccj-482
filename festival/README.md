# 艺术节接力导引系统

多个独立志愿者站台接力导引步行团乘坐多段接驳车。Python + SQLite + HTTP（仅标准库）。
协调台与每个站台各持一个 SQLite 数据库，均可独立重启，状态不丢。

## 运行

```bash
python3 run_demo.py            # 原有团签接力场景（37 项断言）
python3 run_safety_demo.py     # 安全事件封控与恢复场景（77 项断言，推荐先看）
python3 run_charging_demo.py   # 电动车充电协调场景（两车争用唯一充电位，可重复跑）
python3 test_charging_rules.py # 充电 HTTP 边界规则测试
python3 run_settlement_demo.py # 票款结算场景（补传早班回执→两家承运方应收重分配→付款入账，可重复跑）
python3 test_settlement_rules.py # 票款结算 HTTP 边界/并发/重启规则测试（86 项断言）
```

两个脚本都在本地拉起协调台（8900）与站台（`run_demo` 用 S1/S2/S3=8901–8903；
`run_safety_demo` 用 S1–S4=8901–8904），数据库分别落在 `demo_data/`、`safety_data/`，
每次运行重建；断言失败以非零码退出，可重复跑。充电演示用独立协调台（8910），
库落在 `charging_data/`，每次运行重建。票款结算演示用独立协调台（8912），
库落在 `settlement_data/`，每次运行重建；规则测试用临时库与 8922–8927 端口。
所有新路由同样挂载在 `make_coordinator` 上，因此 8900/8910 等任何协调台实例
都自带 `/api/settlement/*`。

## 文件

| 文件 | 角色 |
|---|---|
| `common.py` | SQLite 封装、HTTP 服务/客户端、HMAC 签名、占座模型 |
| `safety.py` | 安全封控纯规则：作用域匹配、重叠并集、清除确认门、必要站台 |
| `charging.py` | 充电协调纯规则与服务：时隙/电量模型、回溯求解、外部预约、现场回执、幂等与重建 |
| `settlement.py` | 票款结算纯规则与服务：承运方/固定票价/日封顶、封顶额度排序分配、累计结算单快照、票务冲销重算、付款单与实付回执、请求标识幂等 |
| `coordinator.py` | 协调台：收团、逐段承诺、合并事实、发放名额、事件登记/发布/更新/清除、封控影响分析、充电 HTTP 路由、票款结算 HTTP 路由 |
| `station.py` | 站台：凭获领名额独立登记到达/上车/下车，断网排队、本地事件与回执、恢复幂等合并 |
| `run_demo.py` | 原有接力演示（失联重启、退团、实际下车释放座位、重放防护） |
| `run_safety_demo.py` | 安全封控/恢复 HTTP 场景（见下） |
| `run_charging_demo.py` | 充电协调 HTTP 场景（两车争用唯一充电位、实充不足、重规划、并发、重启） |
| `test_charging_rules.py` | 充电 HTTP 边界规则测试（互斥、上限、非法登记、未知资源） |
| `run_settlement_demo.py` | 票款结算 HTTP 场景（补传早班发车回执→两承运方应收重分配、冲销、并发开单、付款入账负余额、重启幂等） |
| `test_settlement_rules.py` | 票款结算 HTTP 边界/并发/重启测试（封顶排序、冲销保留他人票款、相抵链、开单竞争、标识冲突） |

## 安全事件封控与恢复

### 数据与顺序事实

- 协调台 `events` 表保存事件当前状态，`event_log` 只追加发布/更新/站台上报/清除流水；
  每个事件由服务在入库事务中分配单调 `seq`（`cid` 为幂等键）。
- 事件的 `occurred_at`（发生时间）只是情报字段，**不参与生效排序**；生效顺序只认
  服务保存的 `seq` 与流水。迟到的旧报告若以新 `cid` 到达，仍按新服务序号立即生效；
  同一 `cid` 重复报告直接返回原事件，不新占序号。
- 事件作用域 `scope = {"stations": ["S2"], "trips": ["T3"]}`，可同时点名站点与班次；
  班次作用域的执法点含其始发站。
- 站台离线登记的本地事件落 `safety_events`（本地 `lseq`），恢复后随 `/api/sync`
  按 `cid` 幂等合并，协调台重新分配 `seq` 并记录 `source=站台`。
- 处置结果落站台 `safety_receipts`，同样按 `id` 幂等合并到协调台
  `safety_receipts` 表。

### 重叠、清除与确认门

- 任一时刻的封控集合是所有 **仍 active** 事件作用域的并集。清除一个重叠事件，
  只要另一个覆盖同站/同班的事件仍 active，风险站不恢复。
- 协调台清除事件后，`event_acks` 中“必要站台”（作用域站点 + 被封班次始发站）
  必须回执 `state=cleared`；在此之前，协调台求解新承诺时把该清除中的事件仍按封控处理
  （确认门）。站台侧只认自己已持久化的事件状态：收到清除快照并落库后才解除本地执法。
- 站台每次成功同步并应用快照后，自动把本地全部事件状态批量回执协调台；
  协调台 `/api/event_ack` 收到 cleared 回执后立即重解。
- 协调台 `GET /api/events` 返回事件、回执矩阵与站台登记：尚未确认收到封控的站台
  （`confirmed=false`）在看板上持续可见，包括断网中的站台。

### 执法点与历史保护

- 站台 `/api/board` 在计算同车连续合并覆盖后，对覆盖的每一段班次调用
  `safety.operation_locked`：命中任一本地持久化 active 事件即拒绝新上车
  （“受影响站点或班次不得再接受新的上车或后段交接”）。
- 站台 `/api/handover` 落地时，若目的站正被本地 active 事件封控，且凭据
  （含随团 carry）与本地事实中都没有对应团段的上车证据，则拒绝这次“新后段交接”；
  对已携带上车回执的在途凭据链放行，保证已在车上的人能落地、下车、被处置。
- 交接凭据落地与下车登记不被封控无条件阻断：已在途人员必须能凭凭据链安全落地、
  实际下车；封控不删除、不改写任何 `facts`（上下车/退团/车辆事件只追加）。
- 协调台 `solve()` 只重解**尚未上车**的段：封控候选过滤掉被锁站点/班次，
  已上车段被事实钉住；封控导致的承诺撤下/改派只作用于 `commitments`（未兑现承诺），
  不回写事实。

### 影响分析

`POST /api/safety/plan {"now": "..."}` 从事实出发返回：

- `affected`：每个仍有未兑现段且最早候选被封的团，给出 `blocked_station`、
  `blocked_trip`（最早被阻断的站和班次）、命中事件 id、以及
  `alternatives`（未封班次、实际空闲座位、是否容得下整团/分量）或 `no_solution`；
- `lock`：当前有效封控站点/班次、有效事件、清除待确认站台；
- `groups`：全部团的状态（completed / available / alternative / no_solution），
  未受影响团给出原承诺，不被连带改派。

### HTTP 端点（新增）

协调台（8900）：

| 方法/路径 | 作用 |
|---|---|
| `POST /api/events/publish`（别名 `POST /api/events`） | 登记并发布封控；字段 `cid?`,`kind`,`severity`,`occurred_at`,`title`,`detail`,`scope{stations,trips}` 或顶层 `scope_stations/scope_trips`,`now`；同 `cid` 幂等 |
| `POST /api/events/update` | 更新说明/严重程度/作用域等，追加 event_log |
| `POST /api/events/clear` | 按 `id` 或 `cid` 清除（重复清除幂等），随后重解 |
| `POST /api/event_ack`（别名 `/api/events/ack`） | 站台批量回执 `{station,now,acks:[{event_id|cid,state,seq}]}` |
| `POST /api/safety/plan` | 封控影响与替代安排/无解分析 |
| `GET /api/events`（别名 `GET /api/safety`） | 事件 + 流水 + 回执矩阵 + 站台登记 |
| `POST /api/sync` | 扩展接收 `events`（站台本地事件）、`receipts`（处置回执）、`acks`，合并后返回含 `event_merge/receipt_merge` 的快照 |

站台（8901–8904）：

| 方法/路径 | 作用 |
|---|---|
| `POST /api/event` | 断网也可登记本地安全事件（`cid` 幂等），立即落库并对本站执法 |
| `POST /api/safety/receipt` | 记录现场处置结果回执（`id` 幂等） |
| `GET /api/events` | 本地事件、回执、当前封控判定与排队计数 |
| `POST /api/sync` | 推送未同步事实/事件/回执并应用快照；成功后自动回执事件状态 |
| `GET /api/state` | 新增 `events/receipts/lock/queued_detail` |

## `run_safety_demo.py` 场景覆盖

时间轴（2026-12-08，调用方传入时钟）：

1. 启动协调台 + S1–S4，登记 5 个班次与 5 个团；初次求解 GA/GB→T2、GD→T3、GC→T5、GE→T1。
2. GA（Mia,Nora）失联前登 T2 并取得交接凭据；T2 出发后协调台按事实把 GB 改配 T3。
3. **S2、S3 两站失联**；协调台发布重叠事件 E1（S2 落石，seq1）、E2（S2+T3 过载，seq2）
   并更新处置说明；S1/S4 同步确认，看板上 S2 未确认持续可见。
4. **失联的 S2 自行登记本地封控 L1**（`LOC-ROCK-S2`）与处置回执，GB/GD 登 T3 被本地
   封控拒绝；离线同步显示事件/回执排队。
4b. 入站团 GE（Wren,Xio）在未封的 S1 登 T1 驶向 S2：无上车回执的伪造链新交接在 S2
    被“新后段交接”拒绝；携带真实上车回执的 GE 凭据在封控站 S2 放行落地并实际下车，
    其 nonce 在 S2 重启后仍在。
5. **S3 为已在途的 GA 落地并实际下车**（凭据携带上车回执，离线核算占座）；
   S3 重启后重放旧交接凭据被“已使用”拒绝；S2 重启后本地封控仍在、仍拒绝上车。
6. 未受影响的 GC 在 S1 登 T5、经 S4 下车，承诺全程 T5 不变。
7. **E1、E2 先后清除**：只清 E1 时 E2 仍封 T3；再清 E2 时清除确认门未开，GB 仍阻断。
8. S2/S3 恢复：L1 与回执幂等合并（L1 发生时间更早但服务 seq=3，仍生效）；
   重推 cid/id 全部判重；S3 携带的 GA 上车回执与 S2 直报合流仅一条上车事实；
   **协调台重启**后事件序号、回执矩阵、事实完整恢复。
9. 清除 L1 后 S2 未回执前确认门仍封 T4；S2 同步并回执 cleared 后重解，GB 获新安排 T4。
10. 恢复后并存校验：旧名额版本 v1 登 T4 被“名额版本已过期”拒绝；旧团签登旧车次 T2
    被“承诺车次不符”拒绝；GA 旧交接凭据重放被拒；GB 凭当前版本登 T4 并在 S3 完成；
    重复同步与旧回执样本重放全部判重；被封控拒绝的旧登记从未成为事实、未重复乘车。
11. GD 15:25 才到，所有窗关闭，安全计划与 failures 给出明确无解（S2/T4）。
12. 终态审计：事件 seq 1→2→3 且全部 cleared，流水含 publish/update/station_report/
    三次 clear；事实计数完整。

## 关键设计（原有部分仍然成立）

- **占座模型**：`occupied(trip)` 由事实计算——上车事实占座，直到同一成员在
  同车上的实际下车事实出现才在后续段释放；计划到达不释放座位。
- **交接凭据**：HMAC 一次性 nonce；carry 随团携带上游事实回执并整体签名，
  落地站离线即可核算；重放即拒，nonce 落库后跨重启有效。
- **名额版本**：每次求解变更使全局版本 +1；站台登记须出示当前版本回执，旧版本拒绝。
- **时间由调用方传入**（便于回放）；事实落库后不可改；安全事件的“生效顺序”
  另由服务 seq/流水决定，不使用事件自带发生时间排序。
- 求解为确定性贪心（全团同车优先，其次沿陪同分量装入最早班次），
  不建模站间行驶时长，仅以离站窗与已出发事实判定可行性。

## 电动接驳车充电协调（`charging.py` + 协调台 `/api/charging/*`）

### 时间、电量与资源模型

- 一个运营日、一个小车场。时间按 **10 分钟整数时隙** 计（区间含起点、不含终点）：
  时隙 `n` 表示当天 `00:00 + n×10` 分钟（如 08:00=48、09:00=54、10:00=60）；
  接口同时收 ISO 时间戳（`now`）与整数时隙，内部统一换算。
- 电量为**非负整数**。车辆登记初始电量与电池上限；充电位登记每时隙最多可供的电量。
- 纳管班次登记固定发车/返场时隙与整趟耗电量，**沿用原班次车辆**
  （同时 upsert 一条 `trips` 记录，现有承诺/事实/占座流程可继续用）。
- 车只能在场且空闲时充电；一辆车与一个充电位在同一时隙都只能参与一次充电；
  充电后电量不得超出电池上限。
- 场地方外部预约占用 `(充电位, 时隙区间)`；与**已生效占位**（其它外部预约、
  已插枪且无结束回执的会话）冲突时拒绝；尚未开始的计划安排不构成硬冲突。

### 计划、执行与电量口径

- `POST /api/charging/publish` 发布或替换当天安排：为全部“尚未实际发车且
  未过发车时隙”的纳管班次求可执行组合（充电位、车辆、时隙、计划电量），
  只要有可执行组合就发布；无解返回 `blocked`（受阻班次+原因）且保留原安排。
- 替换只下线**未开始（planned）**的旧安排（含时隙已过却从未插枪的死安排）；
  已在执行（plugged）的安排与外部预约继续占用资源，求解器绕开它们。
- 规划可按“尚未开始或仍在约定时段内”的充电**预计**电量；在执行的会话只按
  已过去时隙的比例折算，未发生时隙的计划量不会提前计入发车电量。
- **计划时隙结束不等于拔枪或到账**：只有 `unplug` 回执的 `actual_energy`
  才增加已确认电量。充电位/车辆到了预计释放时刻却缺结束回执时，资源不释放，
  看板把该会话标为 `overdue_open`，重新规划仍视其为占用。
- 迟到或不足的实充回执正常入账，并参与下一次求解。

### 现场回执（人工回执模拟，全部幂等、只追加）

- `plug`：值班员按已发布时隙登记插枪（须落在某安排的约定时隙内，可带
  `release_slot` 预计释放时刻）；`unplug`：拔枪并确认本次实充电量。
- `depart`：纳管班次**只能经协调台**登记实际发车，且必须在**约定发车时隙**；
  用**已确认电量**检查能否跑完全程，通过才扣电并写入同一条 `vehicle_departure`
  事实（`facts` 表，供现有接驳流程使用）；不足/超时拒绝，不扣电、不产生事实。
- `return`：登记实际返场。车辆实际返场前不能再次出车或充电。
- 每个回执可带 `cid`（不带则服务生成）；同一 `cid` 原样重送只入账一次，
  服务重启后仍可核对实际占用、电量与当前安排（状态全部由回执重建）。
- 站台经 `/api/sync` 直推纳管班次的 `vehicle_departure/arrival` 事实会被拒绝；
  未纳管班次不受影响，沿用现有流程。

### HTTP 端点（协调台，充电演示用 8910；原协调台 8900 同样挂载）

| 方法/路径 | 作用 | 关键字段 |
|---|---|---|
| `POST /api/charging/vehicles` | 登记/替换车辆 | `vehicles:[{id,initial_soc,capacity}]` |
| `POST /api/charging/spots` | 登记充电位 | `spots:[{id,per_slot}]` |
| `POST /api/charging/trips` | 登记纳管班次（同时 upsert `trips`） | `day,trips:[{id,vehicle,depart_slot,return_slot,energy,...}]` |
| `POST /api/charging/reservations` | 外部预约（冲突即拒，`id` 幂等） | `spot_id,start_slot,end_slot,now` |
| `POST /api/charging/publish` | 发布/替换当天安排（无解保留原安排） | `now` |
| `POST /api/charging/plug` | 现场插枪（`cid` 幂等） | `cid?,vehicle,spot_id,session_id?,release_slot?,now` |
| `POST /api/charging/unplug` | 现场拔枪确认实充（`cid` 幂等） | `cid?,vehicle,session_id?,actual_energy,now` |
| `POST /api/charging/depart` | 纳管班次实际发车（成功才扣电） | `cid?,trip_id,now` |
| `POST /api/charging/return` | 纳管班次实际返场 | `cid?,trip_id,now` |
| `GET/POST /api/charging/state` | 看板：车辆双口径电量、班次就绪度、会话/占用、预约、回执、计划流水 | `now`（POST 时） |

业务拒绝统一以 HTTP 400 + `{"error": 中文原因}` 返回；成功返回 JSON 结构体。
`state` 中车辆同时给出 `confirmed_soc`（只认拔枪/发车回执）与
`projected_soc`（含约定时段内计划的预计量）；班次给出
`ready_by_confirmed/ready_by_projection`，发车执法只认前者。

### `run_charging_demo.py` 场景时间线（2026-12-08，唯一充电位 P1=10/时隙）

1. 登记 VA（25/100）、VB（30/100），外部预约占 P1 时隙 54..56；纳管班次
   TA=VA（62 发/68 返，耗电 60）、TB=VB（60 发/66 返，耗电 50）。
2. 08:00 发布：两车争用 P1，求解器在预约时隙之外排出 VB 补 20、VA 补 35 的组合。
3. 现场回执：VB 足额实充 20；VA 提前拔枪仅实充 10（计划 35），重送回执判重。
4. TB 在约定时隙 60 发车扣电；TA 提前发车被拒、在约定时隙 62 因已确认电量
   35<60 被拒（不扣电、无事实）；TB 返场前 VB 不能充电。
5. 09:30 按实际状态重规划，只补 VA 缺口 25；足额实充后 TA 在时隙 62 正常发车、68 返场。
6. 新增 VC/TD 制造无解：返回受阻原因，仅追加 rejected 流水，原安排保留。
7. 并发：两个替换发布串行化后无重复占位；外部预约与现场插枪抢同一时隙恰好一方成功；
   已插枪会话在后续发布中被钉住。
8. 到预计释放时刻仍不拔枪 → `overdue_open` 且资源不释放；迟到不足的拔枪回执入账。
9. 协调台重启：占用/电量/安排/回执完整恢复，旧 cid 重放仍判重。
10. 纳管闸门：站台直推 TA 发车事实被拒；未纳管 T9 仍走 `/api/sync`。

## 票款结算（`settlement.py` + 协调台 `/api/settlement/*`）

艺术节按实乘向承运方结算票款。财务在现有协调台上登记承运方、给**已有班次**
绑定固定票价、设置本届每人每日票款上限；结算引擎直接消费协调台 `facts` 表中
“已接受的上车/发车事实”，不另建乘车台账。付款用人工回执模拟。
`python3 run_settlement_demo.py`（端口 8912，库 `settlement_data/`，每次重建，
断言失败非零退出）完整演示“断网补传早班发车回执 → 两家承运方应收重分配 →
先前付款单最终入账”的故事；`python3 test_settlement_rules.py` 为 86 项
边界/并发/重启规则断言。

### 计费与封顶口径

- 金额一律为**非负整数分**；承运方/票价绑定与日封顶登记后固定：同内容重复
  登记判重，同键不同内容拒绝（票价、承运方、封顶额均不可改）。
- 一条上车事实只有同时满足：① 其 `trip_id` 在 `st_bindings` 已绑定票价；
  ② `facts` 中存在该班次的 `vehicle_departure` 实际发车事实——才计费。
  迟到的发车回执补传后，相关乘车在下一期自动生效；未绑票价的班次不计费。
- **一次上车按其登记班次（上车事实的 `trip_id`）计一趟**：一条上车事实覆盖
  同车多站（`covers` 多段）也只按登记班次计一次；事实 `members` 中每名团员
  各形成一个乘客趟次，票价取该登记班次的绑定价，实计票款归该趟承运方。
- 乘客身份 = **团 ID（`group_id`）+ 团名单成员名**；按上车事实 `ts` 的本地
  日期（`YYYY-MM-DD`）分别封顶。
- 同一人同一天的有效乘车按 `(上车时间 `ts`, 上车事实 ID 字典序)` 排序，
  依次使用日封顶额度：每趟实计 `charged = min(票价, 剩余额度)`，被封顶挤掉的
  部分记 `capped`（不向任何承运方出账）。因此晚到的早班回执若上车时间更早，
  会在排序中插到最前先占额度，把同人后续班次的实计挤低——承运方之间的应收
  会重新分配，而该乘客当日实计总额可能不变（演示中 Lin 始终 1000 分）。

### 结算单：累计快照 + 逐期相抵，原单不回写

- `POST /api/settlement/statement`（必带 `req_id`）随时出一期。服务在单库
  串行事务内从当前全部已生效上车/冲销事实**从零重算**各承运方截至本期的
  累计应得 `cumulative`，与上一期（最近 seq 结算单）同承运方累计相抵，
  得 `period_amount`（可正可负，即本期增加/扣减）。
- 每期落三张表：`st_statements`（不可变主单，`seq` 单调、`req_id` 唯一、
  快照当时的冲销 ID 列表）、`st_stmt_carriers`（每承运方
  cumulative/previous/period）、`st_stmt_lines`（每条乘客趟次的依据：
  团/成员/事实 ID/日期/上车时间/班次/承运方/票价/当日序/实计/封顶扣减）。
  结算单只追加、不更新、不回写；`GET /api/settlement/statements` 列期，
  `POST /api/settlement/statement/get {"id":...}` 取任意原单全量依据。
- 迟到回执或冲销造成的差额只进入**之后**出的期；即使某乘客总票款没变，
  承运方本期差额照样列示。
- 并发安全：结算计算+落单在 `DB.run` 单事务内持有进程级 SQLite 锁，
  与 `/api/sync` 事实写入、冲销、开单串行化。一条业务变动（一条发车/上车
  事实、一条冲销）的全部下游差额（计费激活 + 封顶重分配 + 各承运方相抵）
  在同一次重算中整体进入同一期；若结算先于该变动提交，则整体进入下一期，
  不会出现半条变动的期。测试用 8 路并发（4 出账 + 2 冲销 + 同标识双发）
  验证序号链、行汇总与相抵链逐期自洽。

### 票务冲销

- `POST /api/settlement/reversal`：`{req_id, fact_id, member, reason, now?}`，
  凭原因冲销**某条上车事实中的一名乘客**。校验事实为 boarding、成员在该事实
  名单内；同一 `(fact_id, member)` 只能冲销一次。
- 冲销只追加 `st_reversals`（含原因与请求标识），**不删除/不改写原上车事实**，
  同一事实中其他乘客的票款照常计算；引擎把该乘客趟次移出后，按剩余有效乘车
  重新排序分配封顶（被释放的额度可能补回其后期乘车，使承运方累计反向调整）。
- 冲销本身不立即改余额；其全部差额在下一期结算单的 `period_amount` 体现。

### 付款单与承运方余额

- `POST /api/settlement/payment`（必带 `req_id`）按承运方开指定金额付款单：
  `amount` 必须为正整数分，且
  `amount ≤ 余额 − 全部 pending 付款单金额`，其中
  `余额 = 累计已出账（各期 period_amount 之和）− 累计实付（已结算单
  result_amount 之和）`，`待确认 = status='pending' 开单金额之和`，
  `可开 = 余额 − 待确认`。校验与占用在同一串行事务内完成，并发开单不会
  重复动用同一笔余额（测试：余额 400 时两单各 400 并发恰好一方成功）。
- `POST /api/settlement/payment/result`（必带 `req_id`）对已开付款单登记
  **一次**最终人工实付结果：`actual_amount` 为 `[0, 开单金额]` 的非负整数；
  登记后订单 `pending → settled`，实付计入累计实付。**不做余额闸门**：
  即使之后结算扣减使承运方余额为负，先前已开付款单的现场结果仍可登记；
  负余额（已付 > 累计已出账）保留在看板上，留待后续票款抵扣。
- `GET /api/settlement/payments` 列全部付款单及各承运方四项金额。

### 幂等、重启与查询

- 出账、冲销、开单、付款结果四类写操作都以 `req_id` 为请求标识：
  `st_idem` 保存请求体规范哈希与首次响应。同一 `req_id` 原样重送
  （同内容哈希）只生效一次并返回首次结果（响应带 `duplicate:true`）；
  同一 `req_id` 携带不同内容一律 HTTP 400 拒绝。所有状态在 SQLite，
  协调台重启后标识与单据仍在，重放依旧判重（演示第 11 节与规则测试
  场景三覆盖）。
- `GET /api/settlement/overview`（别名 `GET /api/settlement/state`）一次返回：
  当前封顶、各承运方 `billed/paid/pending/balance/available`、全部绑定
  （含班次车辆/起终站）、各期结算单摘要、全部付款单、全部冲销、以及
  **按当前事实重算的 live 乘车依据与累计**（出账前也可核对）。

### HTTP 端点（协调台，演示用 8912；8900/8910 同样挂载）

| 方法/路径 | 作用 | 关键字段 |
|---|---|---|
| `POST /api/settlement/carriers` | 登记承运方 | `carriers:[{id,name}]` |
| `POST /api/settlement/bindings` | 给已有班次绑定承运方+固定票价（固定不可改） | `bindings:[{trip_id,carrier_id,price}]` |
| `POST /api/settlement/cap` | 设置每人每日票款上限（固定） | `cap`（非负整数分） |
| `POST /api/settlement/statement` | 出一期结算单（`req_id` 幂等） | `req_id,now?,note?` |
| `POST /api/settlement/statement/get` | 查任意一期原单全量依据 | `id` |
| `GET /api/settlement/statements` | 各期摘要（含每承运方相抵行） | — |
| `POST /api/settlement/reversal` | 冲销某上车事实中的一名乘客（`req_id` 幂等） | `req_id,fact_id,member,reason,now?` |
| `POST /api/settlement/payment` | 按承运方开付款单（`req_id` 幂等） | `req_id,carrier_id,amount,now?,note?` |
| `POST /api/settlement/payment/result` | 登记付款单最终实付（`req_id` 幂等） | `req_id,payment_id,actual_amount,now?` |
| `GET /api/settlement/payments` | 付款单列表 + 各承运方金额 | — |
| `GET /api/settlement/overview` | 结算核对看板（四项金额/单据/冲销/live 依据） | — |

业务拒绝统一 HTTP 400 + `{"error": 中文原因}`。

### 本地 curl 使用片段（端口换成实际协调台）

```bash
# 0) 先有班次（既有 /api/trips）与团名单（/api/groups），上车/发车事实经
#    站台 /api/sync 或协调台 /api/sync 合并（与 run_demo 同一事实通道）。
curl -s localhost:8900/api/settlement/carriers -d \
  '{"carriers":[{"id":"C-A","name":"北辰早运"},{"id":"C-B","name":"南岭接驳"}]}'
curl -s localhost:8900/api/settlement/bindings -d '{"bindings":[
  {"trip_id":"T-EARLY","carrier_id":"C-A","price":600},
  {"trip_id":"T-LATE1","carrier_id":"C-B","price":400},
  {"trip_id":"T-LATE2","carrier_id":"C-B","price":600}]}'
curl -s localhost:8900/api/settlement/cap -d '{"cap":1000}'
# 第一期（早班发车回执尚未补传）
curl -s localhost:8900/api/settlement/statement -d \
  '{"req_id":"bill-1","now":"2026-12-08T12:40:00","note":"首期"}'
# 财务给 C-B 开 1500 分付款单
curl -s localhost:8900/api/settlement/payment -d \
  '{"req_id":"pay-cb-1","carrier_id":"C-B","amount":1500,"now":"2026-12-08T12:45:00"}'
# 断网站台补传早班发车回执（走既有同步通道，单条发车事实）
curl -s localhost:8900/api/sync -d '{"station":"S1","now":"2026-12-08T13:00:00",
  "facts":[{"id":"d-te-01","kind":"vehicle_departure","group_id":null,
  "trip_id":"T-EARLY","vehicle":"VE1","station":"S1","members":"[]","seg":null,
  "covers":"[]","alloc_version":null,"ts":"2026-12-08T07:35:00"}]}'
# 第二期：封顶重分配，C-A +1200、C-B -600（见演示输出）
curl -s localhost:8900/api/settlement/statement -d \
  '{"req_id":"bill-2","now":"2026-12-08T13:05:00"}'
# 冲销 + 第三期；登记先前付款单的人工最终实付；核对看板
curl -s localhost:8900/api/settlement/reversal -d \
  '{"req_id":"rev-1","fact_id":"f-b-l2-zhou","member":"Zhou","reason":"未乘","now":"2026-12-08T13:20:00"}'
curl -s localhost:8900/api/settlement/statement -d '{"req_id":"bill-3","now":"2026-12-08T13:25:00"}'
curl -s localhost:8900/api/settlement/payment/result -d \
  '{"req_id":"payres-cb-1","payment_id":"<付款单 id>","actual_amount":1500,"now":"2026-12-08T13:30:00"}'
curl -s localhost:8900/api/settlement/overview | python3 -m json.tool
```

### `run_settlement_demo.py` 场景时间线（2026-12-08，单位分）

封顶 1000/人/日；绑定 T-EARLY→C-A=600（07:25 上车 Lin+Chen，07:35 发车
回执断网未补）、T-LATE1→C-B=400（Lin 09:05、Zhou 09:06）、
T-LATE2→C-B=600（Lin 12:05、Zhou 12:06）。

1. 第一期（12:40，早班无发车事实不计费）：Lin=400+600 封顶到 1000、
   Zhou 同 → **C-B 累计 2000（本期 +2000），C-A=0**；4 条依据。
2. 凭第一期给 C-B 开 1500 付款单（待确认 1500、可开 500）；600 超额单、
   零金额单、未知承运方单均拒；开单标识重放判重、异内容拒。
3. 补传 `d-te-01` 早班发车回执（重传判重）。
4. 第二期：Lin 同日排序变为 早班600（C-A）→ 上午班400（额度余400）→
   午班0（挤掉600）；Chen 早班 600；Zhou 仍 1000。
   **C-A 累计 1200（本期 +1200）；C-B 累计 1400（本期 −600）**；
   Lin 当日合计仍 1000——总票款不变，差额在两家承运方间重分配。
5. 并发两单各 800 争 C-A 余额 1200：恰好一方成功（胜方占用 800，
   另一方因可开仅 400 被拒）。
6. 冲销 Zhou 午班那一名乘客（原因必填；重放/异内容/重复/越名单均拒），
   第三期 **C-B 累计 800（本期 −600）**，冲销依据随单快照；第一期原单
   仍为 C-B=2000、4 行依据，未回写。
7. 给先前 C-B 的 1500 付款单登记人工实付 1500：此时 C-B 累计已出账 800，
   结果登记无余额闸门仍成功 → **C-B 余额 800−1500=−700（负余额留待抵扣）**；
   C-A 竞争单实付 800 后余额 400。
8. 协调台重启：封顶/四金额/3 期单/2 付款单/1 冲销/幂等表完整恢复；
   旧 `req_id` 重放返回原结果；重启后第四期零差额正常出账。
9. 回归冒烟：`/api/state`、`/api/solve`、`/api/events`、
   `/api/charging/state` 全部正常——团签接力、安全封控、充电流程与票款
   结算共用同一协调台与 SQLite，互不影响。

## 简化与假设

- 演示用共享密钥 HMAC；生产应换每站证书与双向认证。
- “断网”以站台离线标记 + 不调用协调台模拟；真实部署可由网络不可达自然触发同一队列路径。
- 封控作用域为站点/班次两级并集；未建模事件影响的几何区间（如路段里程），
  需要时可在 `safety.py` 扩展作用域匹配而不改执法点。
- 充电模型按单运营日、整数时隙、整数电量建模；计划电量默认均匀落在会话各时隙，
  在执行会话的预计量按已过去时隙比例折算。求解用受限回溯（节点上限保护），
  面向小车场规模；更大规模可换用整数规划而不改回执/占用表结构。
- 充电演示的“现场”由人工 HTTP 回执模拟，无真实充电桩；`cid` 幂等键代替设备报文去重。
