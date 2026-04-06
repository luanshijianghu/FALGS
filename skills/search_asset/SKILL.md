---
name: search_asset
display_name: 搜索资产
description: 按关键词、IP、主机名或资产类型搜索 CMDB 资产信息
allowed_modules:
  - json
  - re
risk_level: low
simulation_hints: ""
---

## 技能概述

在 CMDB 中按多条件组合检索资产记录，支持精确 IP 查询、模糊关键词匹配、类型与状态过滤。

**禁止行为：**
- ❌ 不得同时传递 `ip` 和 `keyword`，IP 精确查询优先级最高，二者互斥
- ❌ `page_size` 不得超过 100，超出时截断为 100
- ❌ 不得修改 `scripts/query_cmdb.py` 返回的原始字段名称和结构
- ❌ 不得补全或伪造 CMDB 中不存在的字段（如 `location`、`owner`）

---

## 工作流程

1. **第一步：参数校验与优先级判断**
   - 对照 [`references/asset_schema.md`](references/asset_schema.md) 中的字段规范逐项校验入参
   - 若 `ip` 非空，进入精确查询模式：忽略 `keyword`、`asset_type`、`status`，只传 `ip`
   - `asset_type` 必须是 `server / network / database / container` 之一，其他值直接拒绝
   - `status` 必须是 `online / offline / maintenance` 之一
   - `page_size` 超过 100 时静默截断为 100

2. **第二步：调用查询脚本**
   - 运行 [`scripts/query_cmdb.py`](scripts/query_cmdb.py) 查询 CMDB 数据
   - 传参格式：`python scripts/query_cmdb.py --ip <> --keyword <> --asset-type <> --status <> --page <> --page-size <>`
   - 脚本返回标准 JSON；若退出码非零，直接将 stderr 包装为 `{"error": "..."}` 返回，**不重试**

3. **第三步：资产类型名称标准化**
   - 对照 [`references/asset_types_catalog.md`](references/asset_types_catalog.md) 将 `asset_type` 转换为中文展示名称
   - `server` → 物理服务器，`network` → 网络设备，`database` → 数据库服务器，`container` → 容器实例
   - `status` 标准化：`online` → 🟢 在线，`maintenance` → 🔧 维护中，`offline` → ⛔ 下线

4. **第四步：输出**
   - 严格按照下方【输出规范】构造 JSON 字符串，赋值给变量 `output`

---

## 输出规范

```json
{
  "total": 5,
  "page": 1,
  "page_size": 20,
  "items": [
    {
      "id": "asset-uuid",
      "hostname": "web-server-01",
      "ip": "192.168.1.100",
      "asset_type": "server",
      "asset_type_label": "物理服务器",
      "status": "online",
      "status_label": "🟢 在线",
      "os": "Ubuntu 22.04",
      "cpu_cores": 8,
      "mem_gb": 32,
      "department": "基础设施部"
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
| [`references/asset_schema.md`](references/asset_schema.md) | 字段枚举值与校验规则 | 第一步 |
| [`references/asset_types_catalog.md`](references/asset_types_catalog.md) | 资产类型枚举与中文标签 | 第三步 |
| [`scripts/query_cmdb.py`](scripts/query_cmdb.py) | 连接 CMDB API 并返回 JSON | 第二步 |
