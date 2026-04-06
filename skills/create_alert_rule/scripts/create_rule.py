#!/usr/bin/env python3
"""
create_rule.py — 创建告警规则
用法：python scripts/create_rule.py --name <> --rule-type <> --metric <> --condition <> --severity <> --channels <> --reason <>

退出码：
  0  成功，stdout 为 JSON
  1  参数错误或 API 调用失败，stderr 为错误说明
"""
import argparse
import json
import os
import sys
import uuid
from datetime import datetime, timezone


def _parse_args():
    parser = argparse.ArgumentParser(description="创建告警规则")
    parser.add_argument("--name", required=True, help="规则名称")
    parser.add_argument("--rule-type", dest="rule_type", required=True,
                        help="规则类型：threshold/anomaly/composite")
    parser.add_argument("--metric", required=True, help="监控指标名称")
    parser.add_argument("--condition", required=True, help="触发条件表达式，如 '> 90'")
    parser.add_argument("--severity", required=True, help="严重级别：critical/high/medium/low")
    parser.add_argument("--channels", default="", help="逗号分隔的通知渠道，如 'email,webhook'")
    parser.add_argument("--reason", required=True, help="变更原因（合规要求，最少 10 字符）")
    return parser.parse_args()


def _call_create_rule_api(payload: dict) -> dict:
    """
    调用规则创建 API。
    实际部署时替换为真实 HTTP 客户端调用；
    此处返回 Mock 数据用于本地测试。
    """
    api_base = os.environ.get("RULE_API_BASE", "http://rule-service:8080")
    # ── 生产替换区 ───────────────────────────────────────
    # import httpx
    # resp = httpx.post(f"{api_base}/api/v1/rules", json=payload, timeout=8)
    # resp.raise_for_status()
    # return resp.json()
    # ─────────────────────────────────────────────────────

    # Mock：模拟创建成功
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rule_id = f"rule-{uuid.uuid4().hex[:8]}"
    return {
        "success": True,
        "rule_id": rule_id,
        "name": payload["name"],
        "rule_type": payload["rule_type"],
        "severity": payload["severity"],
        "notify_channels": payload.get("notify_channels", []),
        "change_reason": payload["change_reason"],
        "created_at": now,
    }


def main():
    args = _parse_args()

    valid_types = {"threshold", "anomaly", "composite"}
    valid_severities = {"critical", "high", "medium", "low"}

    if args.rule_type not in valid_types:
        print(f"参数错误：rule_type 必须是 {valid_types} 之一，收到: {args.rule_type}", file=sys.stderr)
        sys.exit(1)

    if args.severity not in valid_severities:
        print(f"参数错误：severity 必须是 {valid_severities} 之一，收到: {args.severity}", file=sys.stderr)
        sys.exit(1)

    if not args.reason or len(args.reason.strip()) < 10:
        print(f"参数错误：change_reason 至少 10 个字符，收到: '{args.reason}'", file=sys.stderr)
        sys.exit(1)

    notify_channels = [c.strip() for c in args.channels.split(",") if c.strip()]

    payload = {
        "name": args.name,
        "rule_type": args.rule_type,
        "metric": args.metric,
        "condition": args.condition,
        "severity": args.severity,
        "notify_channels": notify_channels,
        "change_reason": args.reason.strip(),
    }

    try:
        result = _call_create_rule_api(payload)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0)
    except Exception as e:
        print(f"API 调用失败：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
