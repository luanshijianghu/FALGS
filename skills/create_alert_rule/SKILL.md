---
name: create_alert_rule
display_name: 创建告警规则
description: 创建新的告警规则，支持阈值、异常检测和复合条件三种类型
allowed_modules:
  - json
  - re
risk_level: high
simulation_hints: "此操作会在监控系统中创建新的告警规则，属于不可逆写操作。severity=critical 或 notify_channels 包含 pagerduty 时影响范围极广，可能触发大规模告警通知。规则创建后立即生效，删除需要额外审批。重点检查：1) severity 是否与实际影响范围匹配；2) condition 表达式是否会产生频繁误报；3) 通知渠道是否恰当。"
---

## 技能概述

在监控系统中创建一条新的告警规则。支持阈值触发（threshold）、异常检测（anomaly）、复合条件（composite）三种规则类型。
本操作属于**高风险变更**，必须严格执行变更审批流程。

**禁止行为：**
- ❌ 未获得用户明确确认，不得直接调用脚本创建规则
- ❌ `name` 字段不得违反 [`references/naming_convention.md`](references/naming_convention.md) 中的命名规范
- ❌ `change_reason` 不得为空或少于 10 个字符
- ❌ 不得修改 `scripts/create_rule.py` 返回的原始字段名称和结构

---

## 工作流程

1. **第一步：参数校验**
   - 对照 [`references/rule_schema.md`](references/rule_schema.md) 中的字段规范逐项校验入参
   - `rule_type` 必须是 `threshold / anomaly / composite` 之一，其他值直接拒绝
   - `severity` 必须是 `critical / high / medium / low` 之一
   - `condition` 表达式格式：`<运算符> <数值>`，运算符限定为 `> >= < <= ==`；其他格式拒绝
   - `change_reason` 最少 10 个字符，不满足时返回参数错误

2. **第二步：命名规范校验**
   - 读取 [`references/naming_convention.md`](references/naming_convention.md) 中的规则命名规范
   - `name` 必须符合格式：`[指标名]_[作用范围]_[触发条件描述]`，例如 `cpu_usage_web_gt90`
   - 若不符合格式，生成一个符合规范的建议名称，返回给 Agent 并等待用户确认，**不得自行使用建议名称**

3. **第三步：风险评估**
   - 对照 [`references/severity_guide.md`](references/severity_guide.md) 评估本次规则的风险等级
   - `severity=critical` 或 `notify_channels` 包含 `pagerduty` 时，标记为高风险变更，输出中必须包含 `"risk_level": "high"` 并暂停，等待用户二次确认
   - 其他情况标记为低风险，正常进入第四步

4. **第四步：调用创建脚本**
   - 仅在用户已明确确认（第三步无高风险，或高风险已获二次确认）后执行
   - 运行 [`scripts/create_rule.py`](scripts/create_rule.py) 创建规则
   - 传参格式：`python scripts/create_rule.py --name <> --rule-type <> --metric <> --condition <> --severity <> --channels <> --reason <>`
   - 脚本返回标准 JSON；若退出码非零，直接将 stderr 包装为 `{"error": "..."}` 返回，**不重试**

5. **第五步：输出**
   - 严格按照下方【输出规范】构造 JSON 字符串，赋值给变量 `output`

---

## 输出规范

**创建成功时：**

```json
{
  "success": true,
  "rule_id": "rule-uuid",
  "name": "cpu_usage_web_gt90",
  "rule_type": "threshold",
  "severity": "critical",
  "risk_level": "low",
  "notify_channels": ["email", "webhook"],
  "change_reason": "服务器 CPU 持续超载需告警",
  "created_at": "2024-01-15T09:00:00Z"
}
```

**高风险，等待用户二次确认时（不调用脚本，直接输出此结构）：**

```json
{
  "pending_confirmation": true,
  "risk_level": "high",
  "risk_reason": "severity=critical 且通知渠道包含 pagerduty，影响范围广",
  "rule_preview": {
    "name": "cpu_usage_web_gt90",
    "severity": "critical",
    "condition": "> 90",
    "notify_channels": ["email", "pagerduty"]
  },
  "message": "检测到高风险变更，请用户确认后继续。"
}
```

**执行失败时：**

```json
{ "error": "<原始错误信息>", "success": false, "rule_id": null }
```

---

## 参考资源

| 路径 | 用途 | 在第几步使用 |
|------|------|------------|
| [`references/rule_schema.md`](references/rule_schema.md) | 字段枚举值与校验规则 | 第一步 |
| [`references/naming_convention.md`](references/naming_convention.md) | 规则命名规范（格式要求与示例） | 第二步 |
| [`references/severity_guide.md`](references/severity_guide.md) | 告警级别定义与风险评估标准 | 第三步 |
| [`references/notify_channels_catalog.md`](references/notify_channels_catalog.md) | 可用通知渠道列表与说明 | 第四步 |
| [`scripts/create_rule.py`](scripts/create_rule.py) | 调用规则管理 API 创建规则并返回 JSON | 第四步 |
