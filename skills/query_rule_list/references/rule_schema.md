# 规则字段规范

## 输入字段枚举

### `rule_type` — 规则类型

| 值 | 中文名 | 说明 | 适用场景 |
|----|--------|------|---------|
| `threshold` | 阈值规则 | 指标超过固定阈值时触发 | CPU > 90%、内存 > 85% |
| `anomaly` | 异常检测规则 | 基于 ML 检测异常波动 | 流量突增/骤降、非周期性波动 |
| `composite` | 复合条件规则 | 多指标逻辑组合（AND/OR）触发 | CPU>90% AND 内存>80% |

**其他值不被接受，直接返回参数错误。**

---

### `severity` — 严重级别

| 值 | 中文名 | 优先级权重 | 建议响应时间 |
|----|--------|----------|------------|
| `critical` | 严重 | 4 | 5 分钟 |
| `high` | 高危 | 3 | 15 分钟 |
| `medium` | 中等 | 2 | 1 小时 |
| `low` | 低危 | 1 | 下一工作日 |

---

## 排序规则

查询结果排序：
1. `severity` 权重降序（critical 在最前）
2. 同 severity 按 `name` 字典序升序

---

## `rule_type` 中文标签映射

用于 `rule_type_label` 字段输出：

```python
RULE_TYPE_LABEL = {
    "threshold": "阈值规则",
    "anomaly": "异常检测规则",
    "composite": "复合条件规则",
}
```

---

## `enabled` 字段说明

| 值 | 含义 | 查询行为 |
|----|------|---------|
| `true` | 仅返回已启用规则 | **默认值** |
| `false` | 仅返回已禁用规则 | 通常用于审计 |
| 未传入 | 同 `true` | — |

---

## 输出字段说明

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | string | 规则唯一 ID |
| `name` | string | 规则名称（命名规范见 `naming_convention.md`） |
| `rule_type` | string | 规则类型枚举 |
| `rule_type_label` | string | 规则类型中文标签（由 Skill 填充） |
| `metric` | string | 监控指标名称 |
| `condition` | string | 触发条件表达式 |
| `severity` | string | 严重级别 |
| `enabled` | bool | 是否已启用 |
| `status_label` | string | 启用状态标签（由 Skill 填充） |
| `notify_channels` | list[str] | 通知渠道列表 |
| `created_at` | string | 创建时间，ISO 8601 格式 |

---

## 分页字段规范

| 字段 | 默认值 | 上限 |
|------|--------|------|
| `page` | 1 | — |
| `page_size` | 20 | **100**（超出静默截断） |
