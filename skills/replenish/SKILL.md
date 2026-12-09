---
name: replenish
when_to_use: 补货、低库存、库存不足、replenish、采购下单
tools: list_alerts, get_inventory, get_supplier, get_price, list_orders, submit_plan, execute_plan, request_approval
---
## 补货流程

1. 先查预计库存：现有 + 在途订单。只处理 projected < safety_stock 的件。
2. 对每个缺货件，选 active 供应商；优先用户记住的偏好，其次比价/交期。
3. 生成计划：每项写清 part_id / supplier_id / qty / unit_price，并计算总价。
4. 总价不得超过用户预算；超预算时按缺口/紧急度取舍，或向用户确认。
5. 用 submit_plan 提交一次批量审批；不要逐笔 create。
6. 批准后 execute_plan；执行完必须对账。
7. 对账失败时，只对缺失项重新 submit_plan，不重复已成功项。
8. 已有在途订单覆盖缺口的件，不要重复下单。
