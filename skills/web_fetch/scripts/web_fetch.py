#!/usr/bin/env python3
"""
web_fetch.py — 安全网页内容获取
用法：python scripts/web_fetch.py --url <url>

功能：
  - GitHub 仓库 URL → GitHub REST API 获取 README（精准）
  - 普通 URL         → httpx GET + HTML 标签清理

安全：
  - 仅允许 http/https 协议（防 SSRF）
  - 拒绝私有 IP / 回环地址（防 SSRF）
  - 内容截断 8000 字符（防 token 爆炸）
  - 请求超时 15 秒

退出码：
  0  成功，stdout 为 JSON
  1  参数错误或执行失败，stderr 为错误说明
"""
import argparse
import ipaddress
import json
import re
import socket
import sys
from urllib.parse import urlparse


# ── 常量 ─────────────────────────────────────────────────────────────────────

_MAX_CONTENT_CHARS = 7_500
_TIMEOUT_SECONDS   = 15

# 私有 / 保留 IP 段（RFC 1918 + 回环 + 链路本地 + IPv6 回环）
_PRIVATE_NETWORKS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),   # 链路本地
    ipaddress.ip_network("::1/128"),           # IPv6 回环
    ipaddress.ip_network("fc00::/7"),          # IPv6 唯一本地
]

# 受信任的公共主机名白名单：企业内网 Split-DNS 可能将其解析到内网代理 IP，
# 但这些域名本身是安全的公共服务，允许绕过 IP 段校验。
# 可通过环境变量 WEB_FETCH_TRUSTED_HOSTS（逗号分隔）扩展。
import os as _os
_DEFAULT_TRUSTED_HOSTS = {
    "github.com", "www.github.com",
    "api.github.com", "raw.githubusercontent.com",
    "pypi.org", "docs.python.org",
    "stackoverflow.com", "pkg.go.dev",
}
_extra = {h.strip() for h in _os.environ.get("WEB_FETCH_TRUSTED_HOSTS", "").split(",") if h.strip()}
_TRUSTED_HOSTS: set[str] = _DEFAULT_TRUSTED_HOSTS | _extra

_GITHUB_REPO_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/\s]+)/([^/\s#?]+)", re.I
)


# ── SSRF 防护 ─────────────────────────────────────────────────────────────────

def _validate_url(url: str) -> tuple[bool, str]:
    """
    校验 URL 安全性：
    1. 协议必须为 http / https
    2. 解析主机名为 IP，拒绝私有 / 回环地址

    返回 (ok: bool, reason: str)
    """
    parsed = urlparse(url)

    if parsed.scheme not in ("http", "https"):
        return False, f"不支持的协议 '{parsed.scheme}'，仅允许 http/https"

    hostname = parsed.hostname
    if not hostname:
        return False, "无法解析主机名"

    # 受信任主机名白名单：跳过 IP 校验（企业 Split-DNS 场景）
    if hostname.lower() in _TRUSTED_HOSTS:
        return True, ""

    # 解析 DNS → IP（SSRF 防护：校验解析后的实际 IP）
    try:
        addr_infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        return False, f"DNS 解析失败：{e}"

    for ai in addr_infos:
        ip_str = ai[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        for net in _PRIVATE_NETWORKS:
            if ip_obj in net:
                return False, f"目标地址 {ip_str} 为私有/保留 IP，拒绝访问（SSRF 防护）"

    return True, ""


# ── GitHub API 抓取 ───────────────────────────────────────────────────────────

def _fetch_github_readme(owner: str, repo: str) -> dict:
    """
    通过 GitHub REST API 获取仓库 README 内容（Markdown 原文）。
    无需 token（60 req/h），有 token 时可提升至 5000 req/h。
    """
    import os
    try:
        import httpx
    except ImportError:
        return {"success": False, "error": "httpx 未安装，请执行 pip install httpx"}

    api_url = f"https://api.github.com/repos/{owner}/{repo}/readme"
    headers = {
        "Accept": "application/vnd.github.raw",
        "User-Agent": "AgentsLangGraph-WebFetch/1.0",
    }
    gh_token = os.environ.get("GITHUB_TOKEN", "")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, follow_redirects=True) as client:
            resp = client.get(api_url, headers=headers)

        if resp.status_code == 404:
            # README 不存在，尝试抓取仓库描述
            return _fetch_github_meta(owner, repo)

        resp.raise_for_status()
        content = resp.text[:_MAX_CONTENT_CHARS]
        return {
            "success": True,
            "url": f"https://github.com/{owner}/{repo}",
            "title": f"{owner}/{repo}",
            "content": content,
            "source": "github_api",
        }
    except httpx.TimeoutException:
        return {"success": False, "error": f"GitHub API 请求超时（{_TIMEOUT_SECONDS}s）"}
    except httpx.HTTPStatusError as e:
        return {"success": False, "error": f"GitHub API 返回 {e.response.status_code}"}
    except Exception as e:
        return {"success": False, "error": f"GitHub API 请求失败：{e}"}


def _fetch_github_meta(owner: str, repo: str) -> dict:
    """当 README 不存在时，从仓库元数据获取描述信息。"""
    import os
    try:
        import httpx
    except ImportError:
        return {"success": False, "error": "httpx 未安装"}

    api_url = f"https://api.github.com/repos/{owner}/{repo}"
    headers = {"User-Agent": "AgentsLangGraph-WebFetch/1.0"}
    gh_token = os.environ.get("GITHUB_TOKEN", "")
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, follow_redirects=True) as client:
            resp = client.get(api_url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        content_parts = []
        if data.get("description"):
            content_parts.append(f"描述：{data['description']}")
        if data.get("language"):
            content_parts.append(f"主要语言：{data['language']}")
        if data.get("topics"):
            content_parts.append(f"标签：{', '.join(data['topics'])}")
        if data.get("stargazers_count") is not None:
            content_parts.append(f"Stars：{data['stargazers_count']}")
        return {
            "success": True,
            "url": f"https://github.com/{owner}/{repo}",
            "title": data.get("full_name", f"{owner}/{repo}"),
            "content": "\n".join(content_parts) or "（仓库无 README 和描述）",
            "source": "github_meta_api",
        }
    except Exception as e:
        return {"success": False, "error": f"获取仓库元数据失败：{e}"}


# ── 通用网页抓取 ──────────────────────────────────────────────────────────────

_HTML_TAG_RE   = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s{3,}")


def _strip_html(html: str) -> str:
    """粗暴清除 HTML 标签 + 压缩多余空白"""
    text = _HTML_TAG_RE.sub(" ", html)
    text = _WHITESPACE_RE.sub("\n", text)
    return text.strip()


def _fetch_url(url: str) -> dict:
    """通用 HTTP 抓取：httpx GET + HTML 清理"""
    try:
        import httpx
    except ImportError:
        return {"success": False, "url": url, "error": "httpx 未安装，请执行 pip install httpx"}

    headers = {"User-Agent": "Mozilla/5.0 (compatible; AgentsLangGraph-Bot/1.0)"}

    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
        resp.raise_for_status()

        content_type = resp.headers.get("content-type", "")
        if "text" not in content_type and "json" not in content_type:
            return {
                "success": False,
                "url": url,
                "error": f"不支持的内容类型：{content_type}（仅支持 text/* 和 JSON）",
            }

        raw_text = resp.text

        # JSON 直接返回（截断）
        if "json" in content_type:
            content = raw_text[:_MAX_CONTENT_CHARS]
        else:
            content = _strip_html(raw_text)[:_MAX_CONTENT_CHARS]

        # 尝试提取页面标题
        title_match = re.search(r"<title[^>]*>([^<]+)</title>", raw_text, re.I)
        title = title_match.group(1).strip() if title_match else url

        return {
            "success": True,
            "url": url,
            "title": title[:200],
            "content": content,
            "source": "http_fetch",
        }
    except httpx.TimeoutException:
        return {"success": False, "url": url, "error": f"请求超时（{_TIMEOUT_SECONDS}s）"}
    except httpx.HTTPStatusError as e:
        return {"success": False, "url": url, "error": f"HTTP {e.response.status_code}"}
    except Exception as e:
        return {"success": False, "url": url, "error": f"请求失败：{e}"}


# ── 主入口 ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="安全网页内容获取")
    parser.add_argument("--url", required=True, help="目标 URL（http/https）")
    args = parser.parse_args()

    url = args.url.strip()

    # 1. URL 格式 + SSRF 校验
    ok, reason = _validate_url(url)
    if not ok:
        print(json.dumps({"success": False, "url": url, "error": reason},
                         ensure_ascii=False, indent=2))
        sys.exit(0)  # 始终 0，让 LocalExecutor 通过 JSON 内容判断成功/失败

    # 2. GitHub 仓库：走 GitHub API
    m = _GITHUB_REPO_RE.match(url)
    if m:
        result = _fetch_github_readme(m.group(1), m.group(2))
    else:
        result = _fetch_url(url)

    # 3. 统一补充 url 字段（防脚本内部漏填）
    result.setdefault("url", url)

    # 始终以退出码 0 结束，让 LocalExecutor 通过 JSON 内容判断成功/失败。
    # 若退出码非 0，LocalExecutor 只读 stderr，会丢失 stdout 中的真实错误原因。
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
