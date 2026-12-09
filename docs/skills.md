# Skill：把流程从 prompt 里抽出来

## 现状

`skills/replenish/SKILL.md` 是一个声明式补货流程：

```md
---
name: replenish
when_to_use: 补货、低库存、库存不足、replenish、采购下单
tools: list_alerts, get_inventory, ..., execute_plan
---
1. 查预计库存（现有 + 在途）
2. 只处理 projected < safety_stock
3. 选 active 供应商，优先偏好，其次比价
4. 生成计划并校验预算
5. submit_plan 一次批量审批
6. 批准后 execute_plan
7. 对账；失败只补缺失项
8. 有在途覆盖的件不重复下单
```

`agent/skills.py`：

- `load_skills()`：解析 front matter
- `select_skill(message)`：关键词路由（生产应换意图分类）
- `system_with_skill(base, message)`：命中时把流程追加到 system prompt

`run_turn` 只在**新会话**时拼接 skill，后续轮次沿用已保存的 system。

## 边界

Skill 只是**流程建议**，不是安全边界：

- 工具仍来自 `tool_registry.py`
- 写操作仍受 `guard`（状态 + approval_id）约束
- ERP 仍校验审批真实性、过期、单次使用
- 模型可以偏离 skill，但绕不过运行时

## 为什么值得抽

- 流程、制度、审批偏好从 prompt 移到 `skills/`，可版本化
- 多流程（补货、寻源、合同、对账）可以按意图路由
- 评测可以按 skill 分组

## 当前局限

- 路由是关键词，不是意图分类
- 只在 session 创建时注入，不能中途切换
- 没有 skill 版本、权限、租户隔离
- skill 变长会改变模型行为，需要回归评测（本次多轮曾出现 4/6，重跑 6/6，说明有方差）
