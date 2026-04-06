---
name: acknowledge_alarm
display_name: 确认告警
description: 确认指定告警，将状态更新为 acknowledged，记录操作人和备注
allowed_modules:
  - json
  - datetime
risk_level: medium
simulation_hints: "此操作会修改告警状态（active→acknowledged），可批量操作最多50条。已 resolved 的告警不可确认，操作不可逆。"
---

## 技能概述

对一条或多条告警执行确认操作，将状态从 `active` 更新为 `acknowledged`，并记录操作人与备注信息。

**禁止行为：**
- ❌ 不得对状态已为 `resolved` 的告警执行确认（已解决告警不可回退）
- ❌ `alarm_ids` 列表不得超过 50 条，超出时拒绝并提示分批操作
- ❌ 不得伪造 `operator` 字段，必须使用当前会话中实际操作人的用户名
- ❌ 不得修改 `scripts/acknowledge.py` 返回的原始字段名称和结构

---

## 工作流程

1. **第一步：参数校验**
   - 对照 [`references/acknowledge_policy.md`](references/acknowledge_policy.md) 中的策略规范校验入参
   - `alarm_ids` 必须为非空列表，长度 1–50；超出时返回参数错误，**不得截断**
   - `operator` 不得为空或含空格，长度 1–64
   - `note` 若存在，长度不得超过 500 字符；超出时截断并在输出中注明

2. **第二步：调用确认脚本**
   - 运行 [`scripts/acknowledge.py`](scripts/acknowledge.py) 执行确认操作
   - 传参格式：`python scripts/acknowledge.py --alarm-ids <id1,id2,...> --operator <> --note <>`
   - 脚本返回标准 JSON；若退出码非零，直接将 stderr 包装为 `{"error": "..."}` 返回，**不重试**

3. **第三步：结果校验**
   - 检查返回的 `failed_ids`：若非空，说明部分告警确认失败
   - 失败原因通常为告警 ID 不存在或状态已为 `resolved`
   - 将失败详情原文附加到输出中，不得丢弃

4. **第四步：输出**
   - 严格按照下方【输出规范】构造 JSON 字符串，赋值给变量 `output`

---

## 输出规范

```json
{
  "success": true,
  "acknowledged_count": 2,
  "failed_ids": [],
  "operator": "zhangsan",
  "note": "已联系相关团队处理",
  "timestamp": "2024-01-15T09:00:00Z"
}
```

**部分失败时：**

```json
{
  "success": false,
  "acknowledged_count": 1,
  "failed_ids": [
    {"id": "alarm-002", "reason": "告警已解决，不可确认"}
  ],
  "operator": "zhangsan",
  "note": "",
  "timestamp": "2024-01-15T09:00:00Z"
}
```

**执行失败时：**

```json
{ "error": "<原始错误信息>", "acknowledged_count": 0, "failed_ids": [] }
```

---

## 参考资源

| 路径 | 用途 | 在第几步使用 |
|------|------|------------|
| [`references/acknowledge_policy.md`](references/acknowledge_policy.md) | 确认策略规则（批量上限、状态约束、note 要求） | 第一步 |
| [`scripts/acknowledge.py`](scripts/acknowledge.py) | 调用告警确认 API 并返回 JSON | 第二步 |
