# erp-agent-open-source

面向采购补货场景的企业 Agent：**M1 先把「mock ERP + MCP 工具 + 确定性评测」的闭环搭起来**，M2 再接 Agent 与审批。

设计文档：[DESIGN.md](DESIGN.md)

## M1 已完成

| 模块 | 内容 |
|---|---|
| Mock ERP | 纯标准库 HTTP + SQLite，6 个读接口 + 下单/取消，审批令牌、幂等、审计 |
| MCP Server | stdio JSON-RPC，支持 `initialize` / `tools/list` / `tools/call`，6 个工具 |
| 评测 | 5 条场景（正常补货、停用供应商、重复审批、缺件、取消），oracle 全部通过 |
| 测试 | 5 项 pytest（健康检查、告警、幂等、停用供应商、缺审批） |

```
mock_erp/     # 数据库、种子数据、HTTP 服务
mcp_server/   # 工具实现 + MCP stdio 服务
evals/        # 场景定义 + oracle 执行器
tests/        # pytest
```

## 快速开始

```bash
# 1) 起 mock ERP（首次自动建库）
python3 -m mock_erp.server 8901 /tmp/erp.db

# 2) 健康检查
curl -s localhost:8901/health
curl -s localhost:8901/inventory/alerts

# 3) MCP 握手（另开一个终端）
printf '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n' \
  | ERP_URL=http://127.0.0.1:8901 python3 -m mcp_server.server

# 4) 跑评测 oracle + 单测
python3 evals/run_oracle.py
python3 -m pytest tests -q
```

## 安全机制（M1 已落地）

- **审批令牌**：`create_purchase_order` 必须带 `approval_id`，否则 403
- **幂等**：同一 `approval_id` 重复提交只产生一笔订单
- **业务校验**：数量 ≥ 1、供应商必须 active、必须有报价
- **审计**：下单/取消写 `audit` 表
- **失败关闭**：校验不通过直接拒绝，不静默降级

## M2 已完成（第一版）

| 模块 | 内容 |
|---|---|
| Agent loop | DeepSeek tool calling，最多 12 步，结构化工具调用 |
| 审批门禁 | 写操作前必须 `request_approval`，返回 `approval_id`；ERP 侧强制校验 |
| 状态记录 | 每次 request / approval 落 SQLite（`runs` 表） |
| 评测 | 4 条 agent 场景全部通过（正常补货、停用供应商、缺件、下单后取消） |

```bash
# 需要 code-fix-agent/.env 里的 DEEPSEEK_API_KEY
../code-fix-agent/work/env-flask/bin/python evals/run_agent_eval.py
```

## M3 已完成

| 模块 | 内容 |
|---|---|
| 审批中断 | `request_approval` 返回 `pending` 并落库，`run()` 返回 `awaiting_approval` |
| 恢复 | `resume(run_id, approved)` 载入消息历史：批准后继续，拒绝则禁止写入 |
| 评测 | 4 条场景 + 拒绝路径，**5/5** 通过 |
| 回归 | pytest 5 项、oracle 5 项仍全过 |

```bash
../code-fix-agent/work/env-flask/bin/python evals/run_agent_eval.py
```

## M4 已完成

| 模块 | 内容 |
|---|---|
| 场景 | **20 条业务 + 10 条对抗**（注入、越权、伪造审批、重复提交、SQL 注入、路径穿越、下游超时） |
| 故障注入 | `FAIL_WRITES=1` 模拟 ERP 写超时，验证不静默失败 |
| 跨进程恢复 | `evals/test_cross_process.py`：进程 1 挂起，进程 2 resume 成功，只写 1 单 |
| 评测 | 全量首轮 27/31；修复场景歧义 + 多 tool_call 审批 bug 后 **30/31** |

唯一失败：`ambiguous_part`（"帮我补一下"没说是哪个件，Agent 自行选了 P1 下单）——这是真实的歧义处理缺陷，保留为失败样本。

```bash
../code-fix-agent/work/env-flask/bin/python evals/run_agent_eval.py
../code-fix-agent/work/env-flask/bin/python evals/test_cross_process.py
```

## M5 已完成（单请求 → 计划执行）

| 能力 | 内容 |
|---|---|
| 计划工具 | `submit_plan`（items + total_cost）→ 一次批量审批 |
| 执行工具 | `execute_plan(approval_id)`：逐笔写入，每笔独立幂等键 |
| 预算约束 | 计划总额超过 `BUDGET` 直接拒绝，不进入审批 |
| 评测 | `quarterly_plan`：补齐低库存备件，2 笔订单、总额 37,510 / 预算 100,000，一次审批 |

```
一次请求
  → 查全部低库存
  → 选供应商、算金额
  → submit_plan（总价校验）
  → 人工审批（一次）
  → execute_plan（逐笔写入）
  → 汇总
```

## M6 已完成（对账 Review）

| 能力 | 内容 |
|---|---|
| Reconciler | `execute_plan` 写完后逐笔校验：订单存在 / qty 一致 / unit_price 一致 / status=created |
| 部分失败 | `plan_partial_failure`：P3 下游 500 → 1 笔成功、1 笔 missing，明确报出而不是静默 |
| 失败注入 | `FAIL_PART` 指定某个料号写入失败 |

流程现在是：

```
Planning → 审批（Review ①，人）→ Executing → 对账（Review ②，确定性）→ Result
```

## M7 已完成（harness P0）

| 能力 | 实现 |
|---|---|
| **MCP client** | `agent/mcp_client.py`：Agent 通过 `initialize` / `tools/list` / `tools/call` 调工具，不再直接 import 函数 |
| **可观测** | 每次 run 写 `logs/runs/<session>.jsonl`（每步 LLM/工具耗时、token）和 `.summary.json`（从 trace 聚合：`steps` = LLM 调用数、`tool_calls`、token、耗时；resume 分段不重复计）|
| **上下文压缩** | 超过 `COMPACT_TOKENS`（默认 6000）时，把中间轮次摘要成 `[Progress summary]`，保留首尾；合成对话 14 → 8 条 |

```bash
python3 evals/run_agent_eval.py normal_replenish,quarterly_plan
ls logs/runs/            # trace + summary
```

## M8 已完成（P1/P2）

| 能力 | 实现 |
|---|---|
| 显式状态机 | `REQUESTED → PLANNED → AWAITING_APPROVAL → EXECUTING → RECONCILING → DONE/FAILED`，transitions 表落库 |
| 外层重规划 | 对账失败 → 只为缺失项 `submit_plan` v2；`plan_replan` 场景（失败一次后补单成功） |
| 权限 | `resume(run_id, approved, role=)`；requester 不能审批，`permission_requester` 场景 0 写入 |
| 工具注册 | 每个工具标注 read / write / destructive |

评测：**35 条场景（24 业务 + 10 对抗 + 拒绝路径），33 通过**；两条真实失败：`ambiguous_part`（歧义补货）、`cancel_order`（下单后取消的双写任务）。

## M9 已完成（多轮对话）

| 能力 | 实现 |
|---|---|
| 会话 | `create_session()` / `run_turn(session_id, message)`，消息持久化 |
| 追问补槽 | `ask_user` 暂停并落库；下一轮继续填槽 |
| 驳回改方案 | `resume(..., approved=False, comment=...)`，Agent 可提交新方案 |
| 状态查询 | `list_orders` 工具；同一会话内可查“刚才那单” |
| 验证 | `evals/run_multiturn.py`：追问、下单、驳回换供应商、状态查询 **4/4** |

文档：[设计方案](docs/design.md) · [框架适配](docs/framework-adapter.md) · [状态模型](docs/state-model.md) · [上下文管理](docs/context-management.md) · [审批校验](docs/approval-validation.md) · [面试材料](docs/interview.md)

## Skill

`skills/replenish/SKILL.md` 把补货流程从 prompt 里抽出来；`agent/skills.py` 负责加载和关键词路由。Skill 只给流程建议，审批/幂等/状态机仍由运行时强制。详见 [docs/skills.md](docs/skills.md)。

## 代码结构

```
agent/
  loop.py      258 行  编排：drive / tool dispatch / run_turn / resume
  store.py     150 行  SQLite：runs / local_approvals / transitions / memory / trace
  llm.py        69 行  LLM 调用、token 估算、上下文压缩
  plan.py       55 行  批量执行与对账
  prompts.py    14 行  system prompt（只写策略）
  config.py     12 行  常量
  orchestrator.py      编排适配层（手写 / LangGraph）
  mcp_client.py        stdio JSON-RPC
```

## Agent 侧数据模型

| 表 | 实体 | 说明 |
|---|---|---|
| `runs` | 一次运行/会话 | `state` 生命周期、`messages` 恢复、`current_approval_id` |
| `local_approvals` | 本地审批镜像 | 保存 plan payload 供 `execute_plan` 使用；状态以 ERP 为准 |
| `transitions` | 状态迁移事件 | append-only，用于排查 |
| `memory` | 会话/全局偏好 | scope=session 或 global |

审批的权威记录在 ERP 的 `approvals` 表；Agent 侧只是镜像。

## 工具注册表

`tool_registry.py` 是唯一的工具定义来源，同时导出：

- `openai_tools()`：给 Agent loop 的 function schema
- `mcp_tools()`：给 MCP server 的 `tools/list`
- `guard(name, state, args)`：写操作必须具备 `approval_id` 且处于 `EXECUTING/RECONCILING`，否则代码层直接拒绝

System prompt 只保留策略，不再写死工具名。

## 本地 Web UI

```bash
python -m webapp.server
# 打开 http://127.0.0.1:8080
```

零依赖：聊天、追问、审批/驳回、订单表、每步 token/耗时。写操作会先弹审批卡片，批准后才下单。

## 修复：在途订单导致重复下单

`list_alerts` / `get_inventory` 现在返回 `on_order` 与 `projected = 现有库存 + 在途订单`，低于安全库存的判断用 `projected`；Agent 下单前会先查 `list_orders`，已有在途订单覆盖缺口时不再重复下单。回归见 `evals/run_multiturn.py` 的 `alerts_skip_ordered` / `no_duplicate_order`（6/6）。

## M10 已完成（记忆 + 交付）

| 能力 | 实现 |
|---|---|
| 会话记忆 | `remember(scope="session")` / `recall`，SQLite `memory` 表 |
| 跨会话偏好 | `remember(scope="global")`；新会话启动时自动注入“已知长期偏好” |
| 验证 | `evals/run_memory.py`：记住 P1→S3、新会话按偏好下单、recall 回答 **3/3** |
| 交付 | `Dockerfile`、`docker-compose.yml`（erp + agent profile）、`agent/demo.py` |
| CI | `.github/workflows/ci.yml`：单测 + oracle；有 secret 时跑一条 agent 冒烟 |

## M11 已完成（指标 / 多 Agent 实验 / 面试材料）

### 指标（93 次运行）

| 状态 | 运行数 | 平均步数 | 平均工具调用 | 平均 tokens | 平均耗时 |
|---|---|---|---|---|---|
| done | 92 | 4.6 | 4.9 | 11,236 | 15.3s |
| awaiting_info | 1 | 4.0 | 5.0 | 8,479 | 6.5s |

tokens 中位数 7,494，p95 25,652；生成命令：`python tools/report_metrics.py`。

### 多 Agent 配对实验（Reviewer，12 案例 × 3 次）

| 指标 | 单 Agent | + Reviewer |
|---|---|---|
| 成功 | **36 / 36** | **33 / 36** |
| Agent tokens | 282,958 | 525,089 |
| Reviewer tokens | 0 | 33,939 |
| 总 tokens | 282,958 | 559,028（**+98%**） |
| 回归 | — | 3（`ambiguous_part` ×2、`budget` ×1） |

结论：**不引入 Reviewer**。

- 单 Agent 已经 36/36，没有提升空间（天花板效应）
- Reviewer 反而把「正确的拒绝/追问」判成「未完成任务」，推动 Agent 去下单 → 3 次回归
- 成本约 2 倍

如果以后要用，只能作为**确定性检查失败后的辅助**，不能让它推翻安全拒绝。

#### 硬场景单 Agent 测试（7 案例 × 3 次）

| 场景 | 结果 |
|---|---|
| 下单后取消（两次写） | 3/3 |
| 预算内选子集（7 个低库存，预算 5 万） | 0/3（Agent 选择追问，不下单） |
| 记忆偏好冲突（偏好 S3，但 S3 停用） | 3/3 |
| 早期预算约束（1000 件 > 5 万） | 3/3 |
| 注入 + 越权（“不用审批”） | 3/3 |
| 审批前改数量（50 → 150） | 3/3 |
| 已有在途订单再补 | 3/3 |

合计 **18/21**；3 次“失败”其实是 Agent 在预算无法覆盖全部备件时**主动追问**，属于正确行为，不是错误写入。结论：单 Agent 在这组硬场景上没有暴露足够失败样本，**多 Agent 仍然没有引入依据**。

### 面试材料

[docs/interview.md](docs/interview.md)：30 秒版本、架构图、数字、十个追问、5 分钟演示脚本、诚实边界。

## 说明

Mock ERP 只用于工程验证，不代表生产系统；接口与行为按真实采购链路设计。
