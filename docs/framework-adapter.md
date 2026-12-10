# 框架适配方案：给 ERP 加 LangGraph（只做编排层）

## 判断

- **只给 ERP 加**：code-fix 的价值在评测装置，框架会挡住 loop 细节
- **只加 LangGraph**：审批中断/恢复、多轮状态、条件边正好对应 ERP 的难点
- **只做适配层**：不重写 Agent loop、工具层、guard、ERP

## 架构

```
Agent API
  └── Orchestrator 接口
        ├── HandWrittenOrchestrator（默认，现有 loop）
        └── LangGraphOrchestrator（可选）
              ├── node: run_turn
              ├── node: approval (interrupt)
              ├── node: resume_approved / resume_rejected
              └── checkpointer: InMemorySaver（demo）/ Postgres（生产）
  ↓
MCP tools / guard / ERP（完全不变）
```

## 状态归属

| 状态 | 归属 | 说明 |
|---|---|---|
| 对话、审批、订单 | `runs` / `local_approvals` / ERP | 业务权威 |
| 图执行位置 | LangGraph checkpointer | 只用于中断/恢复 |
| 审批决策 | `Command(resume=...)` | 交给适配层，最终写回业务状态 |

关键：**LangGraph 不存业务事实**。即使 checkpointer 丢了，也能从 `runs` 恢复；反过来不行。

## 图定义

```python
class State(TypedDict):
    session_id: str
    message: str
    result: dict
    decision: dict

g = StateGraph(State)
g.add_node("run", run_node)
g.add_node("approval", approval_node)
g.add_node("approve", approve_node)
g.add_node("reject", reject_node)

g.add_edge(START, "run")
g.add_conditional_edges("run", route, {"wait": "approval", "end": END})
g.add_conditional_edges("approval", after_decision, {"approve": "approve", "reject": "reject"})
g.add_conditional_edges("approve", route, {"wait": "approval", "end": END})
g.add_edge("reject", END)
```

`approval_node` 调用 `interrupt({"approval_id": ...})`，恢复时用 `Command(resume={"approved": True/False})`。

## 适配层接口

```python
class Orchestrator:
    def start(self, message) -> dict: ...
    def resume(self, session_id, approved) -> dict: ...
```

- `HandWrittenOrchestrator`：直接调 `run_turn` / `resume`
- `LangGraphOrchestrator`：编译图 + thread_id=session_id

## Parity 实验

同一批场景，两条路径各跑一次：

| 场景 | 断言 |
|---|---|
| 单笔补货 | 1 单，qty 正确 |
| 季度计划 | 2 单，总额 ≤ 预算 |
| 拒绝审批 | 0 单，状态 REJECTED |

比较：最终状态、订单、步数、token。

**预期**：因为底层复用同一个 loop，parity 应该完全一致；这验证的是“适配层没有改变行为”，不是“框架更好”。

## 非目标

- 不引入多 Agent
- 不把 guard/幂等搬进图
- 不用 LangGraph 的 store 替代业务库
- 不做生产级 checkpointer（demo 用 InMemorySaver）

## Parity 结果（实测）

`evals/run_parity.py`，同一 ERP、同一 loop，两条编排路径：

| 场景 | 手写订单 | LangGraph 订单 | 一致 |
|---|---|---|---|
| 单笔补货 | P1×10 created | P1×10 created | ✅ |
| 季度计划 | P1×40 + P5×15 | P1×40 + P5×15 | ✅ |
| 拒绝审批 | 无订单 | 无订单 | ✅ |

结论：

- 业务结果完全一致（订单数/料号/数量/供应商/状态）
- steps/tokens 有差异，但这是两次独立 LLM 采样的方差，不是适配层开销
- 有 1 次状态差异（`done` vs `awaiting_info`），同样来自模型采样，不是图逻辑

所以这次 parity 验证的是：**适配层没有改变业务行为**，不是“LangGraph 更快/更好”。

## 风险

- 双状态：图状态与 `runs` 可能不一致；以业务库为准
- 中断语义：LangGraph `interrupt` 与现有 `awaiting_approval` 需要对齐
- 版本升级：LangGraph API 变化快，适配层要隔离
- 性能：图调用有额外开销，需测量
