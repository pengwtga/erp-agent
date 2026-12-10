# 审批校验设计：ERP 不再信任 Agent

## 问题

早期实现里，`approval_id` 只是 Agent 生成的一个字符串：

- Agent 写进本地 SQLite
- ERP 只检查“非空”
- 模型伪造一个 `AP-fake` 也能创建订单

也就是说，**审批记录的所有权在 Agent 手里**，这在生产里不成立。

## 信任边界

```
Agent（不可信）
   │  只能“请求审批”和“提交已批准的写入”
   ▼
审批服务 / ERP（可信）
   │  拥有 approvals 表，校验状态、有效期、单次使用
   ▼
数据库
```

原则：**谁承担风险，谁持有审批记录**。Agent 只能引用 approval_id，不能创造它。

## 表结构

```sql
CREATE TABLE approvals (
  id TEXT PRIMARY KEY,
  status TEXT NOT NULL,        -- pending / approved / rejected
  total REAL NOT NULL,         -- 计划金额（可选）
  max_items INTEGER NOT NULL,  -- 1=单笔；N=批量计划
  plan_hash TEXT,              -- 批量计划的规范化 hash
  used_at TEXT,                -- 单次使用：写入后置位
  expires_at TEXT,             -- 审批有效期
  created_at TEXT NOT NULL
);
```

批量计划会派生**子审批**：`AP-x-0 … AP-x-(N-1)`，每个子审批只能写一笔。这样 N 笔计划必须恰好 N 次写入。

## 接口

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/approvals` | 登记 pending 审批（Agent 请求时） |
| POST | `/approvals/{id}/approve` | 人批准；批量时派生子审批 |
| POST | `/approvals/{id}/reject` | 人驳回 |
| GET | `/approvals/{id}` | 查询状态 |
| POST | `/purchase_orders` | 写入前校验审批 |

## 写入校验（ERP 侧）

`_create_order` 在事务里做：

1. 幂等检查：该 `approval_id` 已有订单 → 返回原订单（200）
2. 审批存在？不存在 → **403 unknown approval_id**
3. `status == approved`？否则 → **403 not approved**
4. `used_at IS NULL`？否则 → **409 already used**
5. `expires_at > now`？否则 → **403 expired**
6. 通过 → 写订单 + 置 `used_at`

这样即使模型伪造、重放、过期重试，都写不进去。

## 有效期

| 阶段 | 默认 | 配置 |
|---|---|---|
| pending | 24 小时 | `PENDING_TTL_MINUTES` |
| approved | 15 分钟 | `APPROVAL_TTL_MINUTES` |

规则：

- 登记时写 pending 的 `expires_at`；批准时检查 pending 是否过期
- 批准后重新写 approved 的 `expires_at`
- 消费时检查是否过期/已使用
- 批量子审批继承父审批的 approved 有效期

**执行前 preflight**：`_execute_plan` 在写第一笔之前，逐个查询所有子审批，任一过期/已用/未批准就直接失败，避免“第一笔成功、第二笔过期”的半执行。

## 生产扩展：按金额分级 TTL

当前是单一 TTL（pending 24h / approved 15min），所有金额一样。生产应按风险分级。

### 策略示例

| 金额 | 审批人 | approved 执行窗口 | 说明 |
|---|---|---|---|
| < 5,000 | 直属主管 | 60 分钟 | 金额小，减少反复审批 |
| 5,000–50,000 | 部门经理 | 30 分钟 | 中等风险 |
| 50,000–200,000 | 总监 | 15 分钟 | 金额大，审批要新鲜 |
| > 200,000 | CEO-1 / 双人审批 | 5 分钟 | 价格/库存变化快，过期重批 |

TTL 指**批准后多久内必须执行完**，不是“多久内必须批”。

### 计算

```python
def approval_ttl_minutes(amount, risk_level):
    if amount < 5_000:
        return 60
    if amount < 50_000:
        return 30
    if amount < 200_000:
        return 15
    return 5
```

- 策略表按租户/品类配置
- 审批服务在批准时计算并写 `expires_at`
- ERP 执行时校验
- 审计记录 `amount / ttl / expires_at / approver`

### 怎么定阈值

不要拍脑袋：

1. 统计“批准 → 执行”的实际耗时分布（P50/P95）
2. 窗口至少覆盖 P95，否则大量审批会过期
3. 按金额分层看 P95，金额大的通常更短
4. 上线后监控“过期重批率”，过高说明窗口太短

### 监控指标

- 过期重批率 = 过期后重新申请的审批数 / 总审批数
- 批准到执行 P95
- 各金额段的 TTL 命中率
- 因过期导致的失败订单数

### 权衡

- 窗口太短：审批频繁过期，采购员反复申请，体验差
- 窗口太长：拿旧审批执行，价格/库存/供应商状态可能已变
- 分级的目标是：**低金额给效率，高金额给新鲜度**

## plan hash

审批时对计划做规范化 hash：

```python
sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")))
```

- `submit_plan` 时写入 approval
- `execute_plan` 前重新计算并比对
- 不一致 → 拒绝执行

作用：防止“审批的是 50 件，执行的是 500 件”。

## 代码位置

| 文件 | 职责 |
|---|---|
| `mock_erp/db.py` | `approvals` 表 |
| `mock_erp/server.py` | 登记/批准/驳回接口；`_create_order` 校验 |
| `agent/loop.py` | `_approve` 向 ERP 登记；`resume` 同步批准/驳回；`_execute_plan` 校验 plan hash |
| `tests/test_approval.py` | 伪造、未批准、重复、批量子审批 |

`TRUST_ANY_APPROVAL` 仅用于 oracle / 单元测试直接写库，生产路径为 False。

## 仍然不够的地方

- `cancel_purchase_order` 还没做同样的审批校验
- 没有审批人身份认证（demo 用 role 参数）
- 没有分布式事务；订单写入与 `used_at` 在同一 SQLite 事务里，跨服务需要 outbox/saga
- 审批有效期硬编码 15 分钟，未做成配置
