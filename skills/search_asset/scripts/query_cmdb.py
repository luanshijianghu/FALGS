#!/usr/bin/env python3
"""
query_cmdb.py — 查询 CMDB 资产信息
用法：python scripts/query_cmdb.py --ip <> --keyword <> --asset-type <> --status <> --page <> --page-size <>

退出码：
  0  成功，stdout 为 JSON
  1  参数错误或 API 调用失败，stderr 为错误说明
"""
import argparse
import json
import os
import sys


def _parse_args():
    parser = argparse.ArgumentParser(description="查询 CMDB 资产")
    parser.add_argument("--ip", default=None, help="精确 IP 查询（最高优先级）")
    parser.add_argument("--keyword", default=None, help="关键词模糊匹配（主机名/IP/部门）")
    parser.add_argument("--asset-type", dest="asset_type", default=None,
                        help="资产类型：server/network/database/container")
    parser.add_argument("--status", default=None, help="资产状态：online/offline/maintenance")
    parser.add_argument("--page", type=int, default=1, help="页码，默认 1")
    parser.add_argument("--page-size", dest="page_size", type=int, default=20, help="每页条数，默认 20")
    return parser.parse_args()


def _call_cmdb_api(params: dict) -> dict:
    """
    调用 CMDB API。
    实际部署时替换为真实 HTTP 客户端调用；
    此处返回 Mock 数据用于本地测试。
    """
    api_base = os.environ.get("CMDB_API_BASE", "http://cmdb-service:8080")
    # ── 生产替换区 ───────────────────────────────────────
    # import httpx
    # resp = httpx.get(f"{api_base}/api/v1/assets", params=params, timeout=8)
    # resp.raise_for_status()
    # return resp.json()
    # ─────────────────────────────────────────────────────

    # Mock 数据（仅开发/测试用）
    mock_items = [
        {
            "id": "asset-001",
            "hostname": "web-server-01",
            "ip": "192.168.1.100",
            "asset_type": "server",
            "status": "online",
            "os": "Ubuntu 22.04",
            "cpu_cores": 8,
            "mem_gb": 32,
            "department": "基础设施部",
        },
        {
            "id": "asset-002",
            "hostname": "db-primary-01",
            "ip": "192.168.1.200",
            "asset_type": "database",
            "status": "online",
            "os": "CentOS 7.9",
            "cpu_cores": 16,
            "mem_gb": 64,
            "department": "数据库团队",
        },
        {
            "id": "asset-003",
            "hostname": "switch-core-01",
            "ip": "10.0.0.1",
            "asset_type": "network",
            "status": "maintenance",
            "os": "Cisco IOS 15.2",
            "cpu_cores": 0,
            "mem_gb": 0,
            "department": "网络团队",
        },
        {
            "id": "asset-004",
            "hostname": "k8s-node-01",
            "ip": "192.168.2.10",
            "asset_type": "container",
            "status": "online",
            "os": "Ubuntu 22.04",
            "cpu_cores": 32,
            "mem_gb": 128,
            "department": "平台工程部",
        },
    ]

    filtered = mock_items

    # IP 精确匹配模式
    if params.get("ip"):
        filtered = [x for x in filtered if x["ip"] == params["ip"]]
    else:
        if params.get("keyword"):
            kw = params["keyword"].lower()
            filtered = [
                x for x in filtered
                if kw in x["hostname"].lower() or kw in x["ip"] or kw in x.get("department", "").lower()
            ]
        if params.get("asset_type"):
            filtered = [x for x in filtered if x["asset_type"] == params["asset_type"]]
        if params.get("status"):
            filtered = [x for x in filtered if x["status"] == params["status"]]

    page = params.get("page", 1)
    page_size = params.get("page_size", 20)
    total = len(filtered)
    start = (page - 1) * page_size
    items = filtered[start: start + page_size]

    _type_label = {
        "server": "物理服务器",
        "network": "网络设备",
        "database": "数据库服务器",
        "container": "容器实例",
    }
    _status_label = {
        "online": "🟢 在线",
        "offline": "⛔ 下线",
        "maintenance": "🔧 维护中",
    }
    for item in items:
        item["asset_type_label"] = _type_label.get(item.get("asset_type", ""), item.get("asset_type", ""))
        item["status_label"] = _status_label.get(item.get("status", ""), item.get("status", ""))

    return {"total": total, "page": page, "page_size": page_size, "items": items}


def main():
    args = _parse_args()

    valid_types = {"server", "network", "database", "container"}
    valid_statuses = {"online", "offline", "maintenance"}

    if args.asset_type and args.asset_type not in valid_types:
        print(f"参数错误：asset_type 必须是 {valid_types} 之一，收到: {args.asset_type}", file=sys.stderr)
        sys.exit(1)

    if args.status and args.status not in valid_statuses:
        print(f"参数错误：status 必须是 {valid_statuses} 之一，收到: {args.status}", file=sys.stderr)
        sys.exit(1)

    params = {
        "ip": args.ip,
        "keyword": args.keyword,
        "asset_type": args.asset_type,
        "status": args.status,
        "page": args.page,
        "page_size": min(args.page_size, 100),
    }
    params = {k: v for k, v in params.items() if v is not None}

    try:
        result = _call_cmdb_api(params)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0)
    except Exception as e:
        print(f"API 调用失败：{e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
