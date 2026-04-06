---
name: query_alarm_list
display_name: 查询告警列表
description: 按条件查询告警记录，支持时间范围、级别、状态、来源过滤
allowed_modules:
  - json
  - datetime
  - re
risk_level: low
simulation_hints: ""
---

## 技能概述

查询告警系统中的告警记录列表，支持按级别、状态、来源、时间范围多维过滤。

**禁止行为：**
- ❌ 不得自行构造或猜测告警 ID
- ❌ `page_size` 不得超过 100，超出时截断而非报错
- ❌ 不得修改 `scripts/fetch_alarms.py` 返回的原始字段名称和结构

---

## 工作流程

1. **第一步：参数校验**
   - 对照 [`references/alarm_fields.md`](references/alarm_fields.md) 中的字段规范逐项校验入参
   - `level` 必须是 `critical / high / medium / low` 之一，其他值直接拒绝
   - `status` 必须是 `active / resolved / acknowledged` 之一
   - `page_size` 超过 100 时静默截断为 100
   - 时间字段若不符合 ISO 8601 格式，立即返回参数错误，**不得自行格式转换**

2. **第二步：调用查询脚本**
   - 运行 [`scripts/fetch_alarms.py`](scripts/fetch_alarms.py) 获取原始告警数据
   - 传参格式：`python scripts/fetch_alarms.py --level <> --status <> --source <> --page <> --page-size <>`
   - 脚本返回标准 JSON；若退出码非零，直接将 stderr 包装为 `{"error": "..."}` 返回，**不重试**

3. **第三步：结果排序**
   - 按 [`references/alarm_level_sla.md`](references/alarm_level_sla.md) 中定义的优先级权重排序
   - 同优先级按 `created_at` 降序（最新在前）

4. **第四步：输出**
   - 严格按照下方【输出规范】构造 JSON 字符串，赋值给变量 `output`

---

## 输出规范

```json
{
  "total": 42,
  "page": 1,
  "page_size": 20,
  "items": [
    {
      "id": "alarm-001",
      "level": "critical",
      "status": "active",
      "source": "web-server-01",
      "message": "CPU 使用率超过 95%",
      "created_at": "2024-01-15T08:30:00Z",
      "updated_at": "2024-01-15T08:35:00Z"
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
| [`references/alarm_fields.md`](references/alarm_fields.md) | 字段枚举值与校验规则 | 第一步 |
| [`references/alarm_level_sla.md`](references/alarm_level_sla.md) | 级别优先级权重定义 | 第三步 |
| [`scripts/fetch_alarms.py`](scripts/fetch_alarms.py) | 连接告警 API 并返回 JSON | 第二步 |
