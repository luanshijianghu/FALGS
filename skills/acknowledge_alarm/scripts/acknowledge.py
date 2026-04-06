#!/usr/bin/env python3
"""
acknowledge.py — 确认告警
用法：python scripts/acknowledge.py --alarm-ids <id1,id2,...> --operator <> --note <>

退出码：
  0  成功，stdout 为 JSON（即使存在 failed_ids）
  1  参数错误或 API 调用失败，stderr 为错误说明
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone


def _parse_args():
    parser = argparse.ArgumentParser(description="确认告警")
    parser.add_argument("--alarm-ids", dest="alarm_ids", required=True, help="逗号分隔的告警 ID 列表")
    parser.add_argument("--operator", required=True, help="操作人用户名")
    parser.add_argument("--note", default="", help="确认备注")
    return parser.parse_args()


def _call_acknowledge_api(alarm_ids: list[str], operator: str, note: str) -> dict:
    """
    调用告警确认 API。
    实际部署时替换为真实 HTTP 客户端调用；
    此处返回 Mock 数据用于本地测试。
    """
    api_base = os.environ.get("ALARM_API_BASE", "http://alarm-service:8080")
    # ── 生产替换区 ───────────────────────────────────────
    # import httpx
    # payload = {"alarm_ids": alarm_ids, "operator": operator, "note": note}
    # resp = httpx.post(f"{api_base}/api/v1/alarms/acknowledge", json=payload, timeout=8)
    # resp.raise_for_status()
    # return resp.json()
    # ─────────────────────────────────────────────────────

    # Mock：模拟 alarm-002 不存在（已解决）
    known_active = {"alarm-001", "alarm-003", "alarm-004", "alarm-005"}
    failed_ids = []
    ack_count = 0
    for aid in alarm_ids:
        if aid in known_active:
            ack_count += 1
        else:
            failed_ids.append({"id": aid, "reason": "告警不存在或状态已为 resolved，不可确认"})

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "success": len(failed_ids) == 0,
        "acknowledged_count": ack_count,
        "failed_ids": failed_ids,
        "operator": operator,
        "note": note,
        "timestamp": now,
    }


def main():
    args = _parse_args()

    # 解析 alarm_ids
    alarm_ids = [x.strip() for x in args.alarm_ids.split(",") if x.strip()]

    if not alarm_ids:
        print("参数错误：alarm_ids 不得为空", file=sys.stderr)
        sys.exit(1)

    if len(alarm_ids) > 50:
        print(f"参数错误：alarm_ids 超过上限 50 条（当前 {len(alarm_ids)} 条），请分批操作", file=sys.stderr)
        sys.exit(1)

    if not args.operator or not args.operator.strip():
        print("参数错误：operator 不得为空", file=sys.stderr)
        sys.exit(1)

    note = args.note
    if len(note) > 500:
        note = note[:500]  # 静默截断

    try:
        result = _call_acknowledge_api(alarm_ids, args.operator.strip(), note)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0)
    except Exception as e:
        print(f"API 调用失败：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
