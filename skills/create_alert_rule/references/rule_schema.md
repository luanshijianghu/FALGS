# 规则字段规范（create_alert_rule）

## 输入字段说明

| 字段 | 类型 | 必填 | 约束 | 说明 |
|------|------|------|------|------|
| `name` | string | 是 | 3–64 字符，只含 `[a-z0-9_]`，以字母开头 | 规则名称，必须符合命名规范 |
| `rule_type` | string | 是 | `threshold / anomaly / composite` 之一 | 规则类型 |
| `metric` | string | 是 | 1–128 字符 | 监控指标名称 |
| `condition` | string | 是 | 见合法格式列表 | 触发条件表达式 |
| `severity` | string | 是 | `critical / high / medium / low` 之一 | 严重级别 |
| `notify_channels` | list[string] | 否 | 见通知渠道目录 | 通知渠道列表，默认 `["email"]` |
| `change_reason` | string | 是 | 最少 10 字符 | 变更原因，合规要求 |

---

## `condition` 表达式合法格式

```
> <正整数或小数>      如：> 90, > 0.8
>= <正整数或小数>     如：>= 95
< <正整数或小数>      如：< 10
<= <正整数或小数>     如：<= 5
== <非负整数>         如：== 0
anomaly_score > <0到1的小数>   如：anomaly_score > 0.8（仅 anomaly 类型）
```

校验正则（threshold/composite 类型）：
```python
import re
CONDITION_PATTERN = re.compile(r'^(>=?|<=?|==)\s*\d+(\.\d+)?$')
```

---

## 字段枚举

### `rule_type`

| 值 | 中文名 | `condition` 格式要求 |
|----|--------|-------------------|
| `threshold` | 阈值规则 | `> / >= / < / <= / ==` 格式 |
| `anomaly` | 异常检测 | `anomaly_score > 0.x` 格式 |
| `composite` | 复合条件 | 与 `threshold` 相同，多条件由逻辑层组合 |

### `severity`

| 值 | 权重 | 默认通知渠道 |
|----|------|-----------|
| `critical` | 4 | `["email", "sms", "pagerduty"]` |
| `high` | 3 | `["email", "slack", "sms"]` |
| `medium` | 2 | `["email", "slack"]` |
| `low` | 1 | `["email"]` |

---

## 输出字段说明

| 字段 | 类型 | 说明 |
|------|------|------|
| `success` | bool | 是否创建成功 |
| `rule_id` | string | 新规则 ID（成功时非空） |
| `name` | string | 实际创建的规则名称 |
| `rule_type` | string | 规则类型 |
| `severity` | string | 严重级别 |
| `risk_level` | string | `high` 或 `low`（由 Skill 评估填充） |
| `notify_channels` | list[string] | 实际配置的通知渠道 |
| `change_reason` | string | 记录的变更原因 |
| `created_at` | string | 创建时间，ISO 8601 格式 |
