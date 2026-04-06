#!/usr/bin/env python3
"""
fetch_alarms.py — 查询告警列表
用法：python scripts/fetch_alarms.py --level <> --status <> --source <> --page <> --page-size <>

退出码：
  0  成功，stdout 为 JSON
  1  参数错误或 API 调用失败，stderr 为错误说明
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone


def _parse_args():
    parser = argparse.ArgumentParser(description="查询告警列表")
    parser.add_argument("--level", default=None, help="告警级别：critical/high/medium/low")
    parser.add_argument("--status", default=None, help="告警状态：active/resolved/acknowledged")
    parser.add_argument("--source", default=None, help="来源主机（模糊匹配）")
    parser.add_argument("--start-time", dest="start_time", default=None, help="开始时间 ISO 8601")
    parser.add_argument("--end-time", dest="end_time", default=None, help="结束时间 ISO 8601")
    parser.add_argument("--page", type=int, default=1, help="页码，默认 1")
    parser.add_argument("--page-size", dest="page_size", type=int, default=20, help="每页条数，默认 20")
    return parser.parse_args()


def _call_alarm_api(params: dict) -> dict:
    """
    调用告警 API。
    实际部署时替换为真实 HTTP 客户端调用；
    此处返回 Mock 数据用于本地测试。
    """
    api_base = os.environ.get("ALARM_API_BASE", "http://alarm-service:8080")
    # ── 生产替换区 ───────────────────────────────────────
    # import httpx
    # resp = httpx.get(f"{api_base}/api/v1/alarms", params=params, timeout=8)
    # resp.raise_for_status()
    # return resp.json()
    # ─────────────────────────────────────────────────────

    # Mock 数据（仅开发/测试用）
    mock_items = [
        {
            "id": "alarm-001",
            "level": "critical",
            "status": "active",
            "source": "web-server-01",
            "message": "CPU 使用率超过 95%",
            "created_at": "2024-01-15T08:30:00Z",
            "updated_at": "2024-01-15T08:35:00Z",
        },
        {
            "id": "alarm-002",
            "level": "high",
            "status": "active",
            "source": "db-primary-01",
            "message": "磁盘使用率超过 85%",
            "created_at": "2024-01-15T07:00:00Z",
            "updated_at": "2024-01-15T07:05:00Z",
        },
        {
            "id": "alarm-003",
            "level": "medium",
            "status": "acknowledged",
            "source": "api-gateway-01",
            "message": "请求延迟超过 500ms",
            "created_at": "2024-01-15T06:00:00Z",
            "updated_at": "2024-01-15T06:30:00Z",
        },
    ]

    # 应用过滤条件
    filtered = mock_items
    if params.get("level"):
        filtered = [x for x in filtered if x["level"] == params["level"]]
    if params.get("status"):
        filtered = [x for x in filtered if x["status"] == params["status"]]
    if params.get("source"):
        filtered = [x for x in filtered if params["source"] in x["source"]]

    page = params.get("page", 1)
    page_size = params.get("page_size", 20)
    total = len(filtered)
    start = (page - 1) * page_size
    items = filtered[start: start + page_size]

    return {"total": total, "page": page, "page_size": page_size, "items": items}


def main():
    args = _parse_args()

    # 参数校验
    valid_levels = {"critical", "high", "medium", "low"}
    valid_statuses = {"active", "resolved", "acknowledged"}

    if args.level and args.level not in valid_levels:
        print(f"参数错误：level 必须是 {valid_levels} 之一，收到: {args.level}", file=sys.stderr)
        sys.exit(1)

    if args.status and args.status not in valid_statuses:
        print(f"参数错误：status 必须是 {valid_statuses} 之一，收到: {args.status}", file=sys.stderr)
        sys.exit(1)

    params = {
        "level": args.level,
        "status": args.status,
        "source": args.source,
        "start_time": args.start_time,
        "end_time": args.end_time,
        "page": args.page,
        "page_size": min(args.page_size, 100),
    }
    # 清除 None 值
    params = {k: v for k, v in params.items() if v is not None}

    try:
        result = _call_alarm_api(params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0)
    except Exception as e:
        print(f"API 调用失败：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
