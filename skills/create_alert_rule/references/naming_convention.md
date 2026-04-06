# 告警规则命名规范

## 标准格式

```
[指标名]_[作用范围]_[触发条件描述]
```

所有字段使用**小写字母、数字、下划线**，不得含空格、中文或特殊符号。

---

## 各字段说明

### 1. 指标名（`metric_name`）

监控指标的简写，使用下划线分隔：

| 原始指标 | 命名缩写 |
|----------|---------|
| `cpu_usage_percent` | `cpu_usage` |
| `mem_usage_percent` | `mem_usage` |
| `disk_usage_percent` | `disk_usage` |
| `http_request_duration_ms` | `request_latency` |
| `http_5xx_rate` | `error_rate_5xx` |
| `db_connections_active` | `db_conn` |
| `network_rx_bytes` | `net_rx` |
| `network_tx_bytes` | `net_tx` |

---

### 2. 作用范围（`scope`）

描述规则监控的目标范围，通常为服务名、集群名或主机类型：

| 示例 | 说明 |
|------|------|
| `web` | Web 服务层 |
| `db` | 数据库层 |
| `api` | API 网关层 |
| `k8s` | Kubernetes 集群 |
| `all` | 全局规则（适用所有主机） |
| `prod` | 生产环境专用 |

---

### 3. 触发条件描述（`condition_desc`）

描述触发阈值，格式：`{运算符缩写}{数值}`：

| 运算符 | 缩写 | 示例 |
|--------|------|------|
| `>` | `gt` | `gt90`（大于 90%） |
| `>=` | `gte` | `gte95`（大于等于 95%） |
| `<` | `lt` | `lt10`（小于 10） |
| `<=` | `lte` | `lte5`（小于等于 5） |
| `==` | `eq` | `eq0`（等于 0，如连接数为 0） |
| 异常检测 | `anomaly` | `anomaly`（用于 anomaly 类型规则） |

---

## 完整命名示例

| 规则描述 | 推荐名称 |
|----------|---------|
| Web 层 CPU 使用率超过 90% | `cpu_usage_web_gt90` |
| 数据库主节点内存超过 85% | `mem_usage_db_primary_gt85` |
| API 网关 5xx 错误率超过 5% | `error_rate_5xx_api_gt5` |
| 全局磁盘使用率超过 95% | `disk_usage_all_gt95` |
| K8s 集群请求延迟异常 | `request_latency_k8s_anomaly` |
| 数据库活跃连接数超过 1000 | `db_conn_prod_gt1000` |

---

## 命名校验规则（正则）

```python
import re
NAMING_PATTERN = re.compile(r'^[a-z][a-z0-9_]{2,63}$')

def is_valid_name(name: str) -> bool:
    return bool(NAMING_PATTERN.match(name))
```

- 以小写字母开头
- 仅含小写字母、数字、下划线
- 长度 3–64 字符
