#!/usr/bin/env python3
"""
fetch_rules.py — 查询告警规则列表
用法：python scripts/fetch_rules.py --name <> --rule-type <> --enabled <> --page <> --page-size <>

退出码：
  0  成功，stdout 为 JSON
  1  参数错误或 API 调用失败，stderr 为错误说明
"""
import argparse
import json
import os
import sys


def _parse_args():
    parser = argparse.ArgumentParser(description="查询告警规则列表")
    parser.add_argument("--name", default=None, help="规则名称关键词（模糊匹配）")
    parser.add_argument("--rule-type", dest="rule_type", default=None,
                        help="规则类型：threshold/anomaly/composite")
    # nargs='?' 兼容两种调用方式：
    #   --enabled          （框架传 bool=True 时生成 flag-only，触发 const='true'）
    #   --enabled true/false （LLM 传字符串时正常解析）
    parser.add_argument("--enabled", nargs="?", const="true", default="true",
                        help="是否只返回启用规则：true/false（默认 true；仅 --enabled 无值时等同 true）")
    parser.add_argument("--page", type=int, default=1, help="页码，默认 1")
    parser.add_argument("--page-size", dest="page_size", type=int, default=20, help="每页条数，默认 20")
    return parser.parse_args()


def _call_rule_api(params: dict) -> dict:
    """
    调用规则管理 API。
    实际部署时替换为真实 HTTP 客户端调用；
    此处返回 Mock 数据用于本地测试。
    """
    api_base = os.environ.get("RULE_API_BASE", "http://rule-service:8080")
    # ── 生产替换区 ───────────────────────────────────────
    # import httpx
    # resp = httpx.get(f"{api_base}/api/v1/rules", params=params, timeout=8)
    # resp.raise_for_status()
    # return resp.json()
    # ─────────────────────────────────────────────────────

    # Mock 数据（仅开发/测试用）
    mock_items = [
        {
            "id": "rule-001",
            "name": "cpu_usage_web_gt90",
            "rule_type": "threshold",
            "metric": "cpu_usage_percent",
            "condition": "> 90",
            "severity": "critical",
            "enabled": True,
            "notify_channels": ["email", "webhook"],
            "created_at": "2024-01-10T08:00:00Z",
        },
        {
            "id": "rule-002",
            "name": "mem_usage_db_gt85",
            "rule_type": "threshold",
            "metric": "mem_usage_percent",
            "condition": "> 85",
            "severity": "high",
            "enabled": True,
            "notify_channels": ["email"],
            "created_at": "2024-01-11T09:00:00Z",
        },
        {
            "id": "rule-003",
            "name": "disk_usage_db_gt85",
            "rule_type": "threshold",
            "metric": "disk_usage_percent",
            "condition": "> 85",
            "severity": "high",
            "enabled": True,
            "notify_channels": ["email"],
            "created_at": "2024-01-12T10:00:00Z",
        },
        {
            "id": "rule-004",
            "name": "request_latency_api_anomaly",
            "rule_type": "anomaly",
            "metric": "http_request_duration_ms",
            "condition": "anomaly_score > 0.8",
            "severity": "medium",
            "enabled": False,
            "notify_channels": ["webhook"],
            "created_at": "2024-01-12T10:00:00Z",
        },
    ]

    filtered = mock_items
    enabled_filter = params.get("enabled", True)

    # 应用过滤条件
    if params.get("name"):
        kw = params["name"].lower()
        filtered = [x for x in filtered if kw in x["name"].lower()]
    if params.get("rule_type"):
        filtered = [x for x in filtered if x["rule_type"] == params["rule_type"]]
    if enabled_filter is True:
        filtered = [x for x in filtered if x["enabled"]]
    elif enabled_filter is False:
        filtered = [x for x in filtered if not x["enabled"]]

    page = params.get("page", 1)
    page_size = params.get("page_size", 20)
    total = len(filtered)
    start = (page - 1) * page_size
    items = filtered[start: start + page_size]

    return {"total": total, "page": page, "page_size": page_size, "items": items}


def main():
    args = _parse_args()

    valid_types = {"threshold", "anomaly", "composite"}
    if args.rule_type and args.rule_type not in valid_types:
        print(f"参数错误：rule_type 必须是 {valid_types} 之一，收到: {args.rule_type}", file=sys.stderr)
        sys.exit(1)

    # 解析 enabled 布尔值
    if args.enabled.lower() == "true":
        enabled = True
    elif args.enabled.lower() == "false":
        enabled = False
    else:
        print(f"参数错误：enabled 必须是 'true' 或 'false'，收到: {args.enabled}", file=sys.stderr)
        sys.exit(1)

    params = {
        "name": args.name,
        "rule_type": args.rule_type,
        "enabled": enabled,
        "page": args.page,
        "page_size": min(args.page_size, 100),
    }
    params = {k: v for k, v in params.items() if v is not None}

    try:
        result = _call_rule_api(params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0)
    except Exception as e:
        print(f"API 调用失败：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
