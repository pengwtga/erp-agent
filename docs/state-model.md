# 状态模型：四张表 + ERP 审批

## 1. 状态归属

| 状态 | 存在哪 | 谁修改 | 含义 |
|---|---|---|---|
| `runs.state` | Agent `runs` 表 | Agent | 一次运行走到哪一步 |
| `local_approvals.status` | Agent `local_approvals` 表 | Agent（镜像） | 本地审批镜像状态 |
| `approvals.status` | ERP `approvals` 表 | ERP / 审批服务 | 权威审批状态 |
| `approvals.used_at` | ERP | ERP | 是否已被某次写入消费 |
| `transitions` | Agent | Agent | append-only 状态迁移事件 |

**一个 run 可以有多个 approval**：首次计划、被驳回后重提、取消，都是新的 approval。所以是 `runs 1:N local_approvals`。

## 2. `runs.state` 状态机

![runs.state 状态机](state-machine.png)

补充两条图里容易漏的路径：

1. **同一会话里再来一条用户消息**：`runs.state` 从 `DONE` 回到 `REQUESTED`，session/run id 不变（图底部虚线）。
2. **纯提问**：`REQUESTED → 读工具或直接回答 → finish → DONE`，不经过 `PLANNED / AWAITING_APPROVAL`，也不写（图中蓝色虚线框）。

### 三种轮次入口

| 轮次类型 | 入口消息 | 起始状态 |
|---|---|---|
| 新提问 | 用户消息 | `REQUESTED` |
| 审批恢复 | 人的批准/驳回 | `AWAITING_APPROVAL`，不经过 `REQUESTED` |
| 回答追问 | 用户补充 | `AWAITING_INFO → REQUESTED` |

所以“每轮都从用户提问开始”不准确：只有新提问和补充追问是；审批恢复是从 `AWAITING_APPROVAL` 继续。

纯提问也可能调用工具（查库存、查价格），但都是读操作；是否调用由模型决定，状态上不区分“有没有调工具”，只看是否走到 `finish`。

约束：写工具（`create_purchase_order` / `cancel_purchase_order` / `execute_plan`）只允许在 `EXECUTING` 或 `RECONCILING`。

## 3. `local_approvals.status`

```
pending ──resume(approved)──▶ approved
pending ──resume(rejected)──▶ rejected
```

它只是镜像；真正能不能写由 ERP 判断。一个 run 可以同时存在多个历史 approval，`runs.current_approval_id` 指向最新一个。

## 4. ERP `approvals.status`

```
pending ──人批准（写 expires_at）──▶ approved
pending ──人驳回──────────────▶ rejected
approved ──create/cancel 消费──▶ used
approved ──超过 expires_at─────▶ expired
```

批量计划批准时派生 `AP-x-0 … AP-x-(N-1)` 子审批，每个只能消费一次。

## 5. 表关系

```
runs 1 ─── N local_approvals        (local_approvals.run_id)
runs 1 ─── N transitions            (transitions.session_id = runs.id)
runs 1 ─── N memory                 (memory.scope = run_id 或 global)

local_approvals.id  ==  ERP approvals.id     （同一 id 的镜像）
ERP approvals 1 ─── N 子审批        (AP-x-0 … AP-x-(N-1))
```

- `local_approvals.id` 与 ERP `approvals.id` 相同，便于对照
- 子审批只存在于 ERP，Agent 不需要落库
- `transitions.session_id` 永远是 `runs.id`，不是 approval id
- `memory.scope` 是 run id 或 `global`

## 6. 具体例子：批量补货 + 部分失败 + 重规划

请求：

> P1 补 40 件，P5 补 15 件，预算 10 万

### 时间线

| 步骤 | 操作 | runs.state | local_approvals | ERP approvals |
|---|---|---|---|---|
| 1 | 创建会话 | NEW | — | — |
| 2 | 用户消息 | REQUESTED | — | — |
| 3 | `submit_plan`（P1 40 + P5 15，总额 37,760） | PLANNED → AWAITING_APPROVAL | AP-a `pending`，plan_hash=H1 | AP-a `pending`，max_items=2 |
| 4 | 人批准 | EXECUTING | AP-a `approved` | AP-a `approved`，派生 AP-a-0 / AP-a-1 |
| 5 | `execute_plan(AP-a)` | RECONCILING | AP-a `approved` | AP-a-0 `used`；AP-a-1 写入失败 |
| 6 | 对账 | RECONCILING | — | 只有 P1 订单；P5 `missing` |
| 7 | `submit_plan`（只补 P5） | PLANNED → AWAITING_APPROVAL | AP-b `pending`，plan_hash=H2 | AP-b `pending`，max_items=1 |
| 8 | 人批准 | EXECUTING | AP-b `approved` | AP-b `approved` |
| 9 | `execute_plan(AP-b)` | RECONCILING | AP-b `approved` | AP-b `used`；P5 订单 created |
| 10 | `finish` | DONE | — | — |
| 11 | 同一会话再来一条消息 | DONE → REQUESTED | — | — |

### 关键点

- 第 5 步 `execute_plan` 前会重算 H1；如果 plan 被改过，直接拒绝，不会写
- 第 5 步 P5 失败，但 P1 已 `used`；**不会回滚已完成部分**
- 第 7 步只重提 P5，不会重复 P1
- 第 8 步新审批，旧 AP-a 已用尽，不能复用

### 驳回分支

| 步骤 | runs.state | local_approvals | ERP |
|---|---|---|---|
| `resume(rejected)` | REJECTED | AP-a `rejected` | AP-a `rejected` |
| 模型尝试 `create` | REJECTED | — | guard 拒绝（状态不对） |

### 取消分支

| 步骤 | runs.state | 审批 |
|---|---|---|
| `request_approval` | AWAITING_APPROVAL | AP-c pending |
| `resume(approved)` | EXECUTING | AP-c approved |
| `cancel_purchase_order(order_id, AP-c)` | EXECUTING | ERP 消费 AP-c，订单变 cancelled |

## 7. `transitions` 表记录什么

**它不是写操作日志，是状态机事件日志。**

唯一写入点是 `_transition(run_id, to_state, detail)`，调用者包括：

- `run_turn`：新消息 → REQUESTED
- `submit_plan` / `request_approval`：PLANNED / AWAITING_APPROVAL
- `ask_user`：AWAITING_INFO
- `resume`：EXECUTING / REJECTED
- `execute_plan`：RECONCILING
- `finish`：DONE
- 超过步数：FAILED

字段：

| 字段 | 含义 |
|---|---|
| `session_id` | 永远是 `runs.id`，不是 approval id |
| `from_state` | 变化前状态 |
| `to_state` | 变化后状态 |
| `ts` | 事件时间 |
| `detail` | 审批 id、plan 摘要、角色等 |

示例：

```sql
SELECT from_state, to_state, detail FROM transitions
WHERE session_id = 'run-a1b2' ORDER BY ts;
```

```
REQUESTED -> PLANNED        plan with 2 items, total 37760
PLANNED -> AWAITING_APPROVAL AP-a
AWAITING_APPROVAL -> EXECUTING role=approver
EXECUTING -> RECONCILING    AP-a
RECONCILING -> PLANNED      replan P5
...
DONE -> REQUESTED           new message in same session
```

用途：

1. **排查卡住**：看最后一条迁移就知道停在哪个状态、为什么
2. **审计时间线**：每步耗时 = 相邻 `ts` 相减
3. **回放**：重建一次运行的状态序列

不能做的事：

- 不能反推当前状态——当前状态看 `runs.state`
- 不是写操作日志——写操作在 ERP `audit` 和 `logs/runs/<session>.jsonl`

## 8. 一致性与边界

- `runs.state=EXECUTING` 的前提是本地 + ERP 都批准；如果 ERP approve 调用失败，只打印警告，本地会领先于 ERP（已知缺陷）
- `execute_plan` 先切 `RECONCILING` 再校验 hash；如果 hash 不匹配，状态停在 `RECONCILING`，不会自动转 `FAILED`
- `used_at` / `expires_at` 只在 ERP 校验，Agent 侧只做快速失败提示
- `transitions` 是审计日志，不是状态机本身；不能用它反推“当前状态”
