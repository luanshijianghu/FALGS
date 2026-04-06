# 告警级别优先级权重与 SLA 定义

## 优先级权重表

用于对查询结果进行排序（权重越高越优先）：

| 级别 | 权重 | 响应 SLA | 解决 SLA |
|------|------|----------|----------|
| `critical` | 4 | 5 分钟内响应 | 30 分钟内解决 |
| `high` | 3 | 15 分钟内响应 | 2 小时内解决 |
| `medium` | 2 | 1 小时内响应 | 8 小时内解决 |
| `low` | 1 | 下一工作日响应 | 72 小时内解决 |

## 排序规则

1. **第一排序键**：`level` 权重降序（critical 在最前）
2. **第二排序键**：`created_at` 降序（同级别中最新的告警在前）

## 排序实现（Python 参考）

```python
LEVEL_WEIGHT = {"critical": 4, "high": 3, "medium": 2, "low": 1}

items.sort(
    key=lambda x: (
        -LEVEL_WEIGHT.get(x.get("level", "low"), 0),
        x.get("created_at", ""),           # 字符串降序需取反或反转
    ),
    reverse=False,
)
# 注意：created_at 降序需单独处理，不能简单 reverse=True
# 推荐做法：
items.sort(
    key=lambda x: (
        -LEVEL_WEIGHT.get(x.get("level", "low"), 0),
        -(ord(x.get("created_at", "0")[0]) if x.get("created_at") else 0),
    )
)
# 或使用 functools.cmp_to_key 进行多键降序排序
```

## SLA 违规判断

若 `created_at` 距当前时间超过响应 SLA 且 `status == "active"`，表示该告警已违反 SLA：

```python
from datetime import datetime, timezone, timedelta

SLA_RESPONSE = {"critical": 5, "high": 15, "medium": 60, "low": 1440}  # 分钟

def is_sla_violated(alarm: dict) -> bool:
    level = alarm.get("level", "low")
    created = datetime.fromisoformat(alarm["created_at"].replace("Z", "+00:00"))
    elapsed = (datetime.now(timezone.utc) - created).total_seconds() / 60
    return elapsed > SLA_RESPONSE.get(level, 1440) and alarm.get("status") == "active"
```
