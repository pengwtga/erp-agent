# 上下文管理设计（现状 + 复盘）

## 1. 两层机制

| 层 | 做什么 | 位置 | 触发 |
|---|---|---|---|
| 单条工具结果截断 | 限制一条 tool message 的长度 | `agent/loop.py` | 每次工具返回 |
| 历史压缩 | 把中间轮次总结成一段 | `agent/llm.py::_compact` | 每步 LLM 调用前 |

### 单条截断

```python
messages.append({"role": "tool", "tool_call_id": ..., "content": text[:3000]})
```

- 通用工具（查库存、比价、订单列表）统一截到 3000 字符
- 结构化小结果（approval_id、ask_user 的问题、submit_plan 的回执）不截断
- trace 里只留 `args[:200]`、`history` 里 `text[:300]`，用于排查

### 历史压缩

```python
def _compact(messages, session_id):
    user_idx = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if len(user_idx) <= 4:
        return messages
    cut = user_idx[-3]
    head, middle, tail = messages[:2], messages[2:cut], messages[cut:]
    summary = _summarize(json.dumps(middle)[:12000])
    return head + [{"role": "user", "content": "[Progress summary] " + summary}] + tail
```

- 阈值：`COMPACT_TOKENS = 6000`，估算方式 `len(json)/4`
- 保留：system + 第一条 user + 最近 3 个 user 轮次
- 中间部分交给一次 LLM 调用总结（`temperature=0`，最多 600 tokens）
- 失败时原样返回，不阻塞主流程

## 2. 为什么有的工具结果截、有的不截

设计意图是**按信息密度**分：

| 类型 | 例子 | 策略 |
|---|---|---|
| 高频、长、可重查 | 订单列表、库存行、价格表 | 截断，必要时模型再查 |
| 小、关键、不可丢 | approval_id、追问、计划回执 | 不截断 |
| 报错 | ERP 4xx/5xx | 保留主要信息，但当前也被 3000 截断 |

**现状的问题**：并没有真正的“按工具”策略，只是通用路径统一 `[:3000]`，少数分支例外。所谓“有的不截”是代码路径差异，不是配置。

## 3. 复盘：当前设计不妥的地方

1. **压缩触发依赖 user 轮数**
   `len(user_idx) <= 4` 直接返回。如果一次任务只有 2 轮但中间几十次工具调用，永远不会压缩。

2. **token 估算太粗**
   `字符数/4` 对中文、JSON、工具输出都不准；可能低估，直到 API 报超长才发现。

3. **截断没有标记**
   `text[:3000]` 可能把 JSON 截成非法结构，模型看到半截数据却不知道；也没有“调用 offset 继续读”的提示。

4. **压缩是“按 user 轮切”，不是“按信息价值切”**
   早期说过的预算、供应商偏好可能被总结掉；而最近 3 轮里可能全是无关查询。

5. **摘要以 user 角色注入**
   `[Progress summary]` 作为 user message，模型可能把它当新指令，而不是背景。

6. **没有 pinned facts**
   预算、审批 id、已下单项这些“绝不能丢”的事实没有单独保留，完全依赖摘要模型。

7. **压缩成本没计入 usage**
   `_summarize` 的 token 没有加到 `usage`，成本报表偏低。

8. **可能连续压缩**
   压缩后仍超阈值，下一步会再次压缩，摘要套摘要。

9. **没有校验**
   摘要是否保留了关键事实、是否与 DB 状态一致，没有任何断言。

## 4. 改进方案

### 4.1 pinned facts（最高优先级）

每轮从状态库重建一个不可压缩的块：

```
当前事实（由系统注入，不是模型总结）：
- 预算：100000
- 已下单：P1 x40 (AP-a-0)
- 待审批：无
- 用户偏好：P1 -> S3
```

来源是 `runs`、`local_approvals`、ERP orders，而不是摘要。摘要可以丢，这个块不能丢。

### 4.2 结构化摘要

摘要不要自由文本，要求固定字段：

```json
{"goal": "...", "constraints": ["预算 5 万"], "decisions": ["P1 选 S1"],
 "completed": ["P1 已下单 40"], "pending": ["P5 待审批"], "errors": ["P3 无报价"]}
```

校验：字段齐全、预算/审批 id 必须出现；否则不替换原文。

### 4.3 触发条件改为 token

- 用真实 tokenizer 或至少 `len(text)` 分语言估算
- 阈值设为上下文的 60%–70%，预留工具结果空间
- 不再依赖 user 轮数；单轮长任务也能压缩

### 4.4 截断策略

```python
def truncate(text, limit=3000):
    if len(text) <= limit: return text
    return text[:limit*2//3] + "\n...[truncated %d chars; re-query with narrower args]...\n" + text[-limit//3:]
```

- 保留头尾，中间明确标记
- JSON 输出优先保留结构（解析后裁剪数组，而不是切字符串）
- 每个工具可配 `max_chars`，例如 `list_orders=2000`、`get_price=200`

### 4.5 压缩边界

- 只在 **user 消息处切**，保证 assistant/tool 成对
- 保留最近 N 条 **tool 结果**（不只是 user 轮）
- 压缩后校验消息序列合法：每个 `tool_call_id` 都有对应 tool message

### 4.6 成本与可观测

- 摘要调用 token 计入 usage
- trace 记录 `before_tokens`、`after_tokens`、`summary_chars`
- 指标：压缩次数、平均压缩比、压缩后任务成功率

## 5. 怎么保证压缩是合理的

三条硬约束 + 三类测试。

### 硬约束

1. **事实不丢**：预算、审批 id、已下单项必须出现在 pinned facts
2. **消息合法**：压缩后不能出现孤立 tool message 或缺失 tool result
3. **可回查**：摘要里提到的数据必须能从工具/DB 重新查到，不能是模型编的

### 测试

| 测试 | 做法 |
|---|---|
| 事实保留 | 构造 20 轮对话，中途说“预算 5 万”，压缩后问“预算是多少”，必须答对 |
| 序列合法 | 压缩后跑一次 LLM，不能出现 400 tool_calls 错误 |
| 任务回归 | 35 条场景 + 多轮 6 条，压缩开/关配对，成功率不能下降 |
| 成本 | 压缩前后 token、延迟对比 |

### 验收门槛

- 事实保留测试 100%
- 压缩后 400 错误 0
- 任务成功率下降不超过 2 个百分点
- token 降低 ≥20% 才算有效

## 6. 尝试与回退（实测负结果）

按上面的方案做了第一版：

- 每轮注入 pinned facts（system 或 user 后缀）
- 压缩触发改为 token 阈值（不再看 user 轮数）
- 单轮任务用 `_trim_old_tools` 清空旧工具输出

结果回归：

| 场景 | 基线 | 改后 |
|---|---|---|
| `plan_partial_failure` | 通过 | 失败（0 单） |
| 多轮 6 项 | 6/6 | 4/6 |
| `quarterly_plan` | 通过 | 时好时坏 |

**已全部回退。**

原因分析：

1. **system 角色的快照改变了模型行为**：第二个 system 消息稀释了原 prompt，模型开始重复申请审批
2. **裁剪旧工具输出会删掉关键证据**：即使 facts 里有 `approval AP-x plan: P1 40`，模型仍倾向重新规划
3. **`/3` 的 token 估算让压缩触发过早**：摘要丢掉了最近一次 `execute_plan` 的失败细节，导致重规划判断错误

结论：

- pinned facts 不能作为“又一段自然语言”塞进对话；应该做成**结构化状态**（例如一个只读 `get_state` 工具，或注入到工具结果而不是 user/system）
- 裁剪必须保护含 `approval_id` / plan / reconcile 的 tool message，按 `tool_call_id` 映射工具名，而不是按长度
- 压缩实验要能在**长对话**上单独验证，不能直接在主路径开

## 7. 实测触发率

对现有 288 次运行 trace 统计：

| 事件 | 次数 |
|---|---|
| `compact` | 2 |
| `trim_tools` | 0 |

压缩路径**几乎没被真实触发**：ERP 场景大多 1–3 轮，单轮任务靠 3000 字符截断就够。

因此当前结论：

- 没有长对话负载证据前，不继续优化压缩
- 先做 [长对话评测](long-conversation-eval.md)，再决定是否重启 pinned facts / 结构化摘要

## 8. 面试一句话

> 上下文管理分两层：单条工具结果按信息密度截断，历史按 token 阈值压缩；但压缩不能靠模型总结一切，预算、审批 id、已下单项必须从状态库重建为 pinned facts，再用事实保留测试和配对评测保证不退化。
