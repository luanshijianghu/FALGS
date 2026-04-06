---
name: query_rule_list
display_name: 查询规则列表
description: 查询告警规则和监控策略，支持按名称、状态、类型过滤
allowed_modules:
  - json
risk_level: low
simulation_hints: ""
---

## 技能概述

查询已配置的告警规则和监控策略列表，支持按规则名称、类型、启用状态多维过滤，输出结果包含规则详情及通知渠道信息。

**禁止行为：**
- ❌ 不得自行构造或猜测规则 ID
- ❌ `page_size` 不得超过 100，超出时截断而非报错
- ❌ 不得修改 `scripts/fetch_rules.py` 返回的原始字段名称和结构

---

## 工作流程

1. **第一步：参数校验**
   - 对照 [`references/rule_schema.md`](references/rule_schema.md) 中的字段规范逐项校验入参
   - `rule_type` 必须是 `threshold / anomaly / composite` 之一，其他值直接拒绝
   - `enabled` 若传入，必须为布尔值 `true` 或 `false`；默认值为 `true`（只查询已启用规则）
   - `page_size` 超过 100 时静默截断为 100

2. **第二步：调用查询脚本**
   - 运行 [`scripts/fetch_rules.py`](scripts/fetch_rules.py) 获取原始规则数据
   - 传参格式：`python scripts/fetch_rules.py --name <> --rule-type <> --enabled <> --page <> --page-size <>`
   - 布尔参数 `--enabled` 传入字符串 `"true"` 或 `"false"`
   - 脚本返回标准 JSON；若退出码非零，直接将 stderr 包装为 `{"error": "..."}` 返回，**不重试**

3. **第三步：结果排序与标注**
   - 按 `severity` 降序排列：`critical` > `high` > `medium` > `low`
   - 同 severity 按 `name` 字典序升序
   - 对 `enabled=false` 的规则（若查询返回了禁用规则），在输出中追加标注 `"status_label": "⚠️ 已禁用"`
   - 对照 [`references/rule_schema.md`](references/rule_schema.md) 中的 `rule_type` 映射，补充 `rule_type_label` 字段

4. **第四步：输出**
   - 严格按照下方【输出规范】构造 JSON 字符串，赋值给变量 `output`

---

## 输出规范

```json
{
  "total": 3,
  "page": 1,
  "page_size": 20,
  "items": [
    {
      "id": "rule-uuid",
      "name": "CPU 高使用率告警",
      "rule_type": "threshold",
      "rule_type_label": "阈值规则",
      "metric": "cpu_usage_percent",
      "condition": "> 90",
      "severity": "critical",
      "enabled": true,
      "status_label": "✅ 已启用",
      "notify_channels": ["email", "webhook"],
      "created_at": "2024-01-10T08:00:00Z"
    }
  ]
}
```

**执行失败时：**

```json
{ "error": "<原始错误信息>", "total": 0, "items": [] }
```

---

## 参考资源

| 路径 | 用途 | 在第几步使用 |
|------|------|------------|
| [`references/rule_schema.md`](references/rule_schema.md) | 字段枚举值、类型映射与校验规则 | 第一步、第三步 |
| [`scripts/fetch_rules.py`](scripts/fetch_rules.py) | 连接规则管理 API 并返回 JSON | 第二步 |
