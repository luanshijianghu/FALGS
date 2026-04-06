---
name: web_fetch
display_name: 网页内容获取
description: 访问指定 URL，提取网页正文或 GitHub 仓库 README 并返回文本内容，仅限管理员使用
allowed_modules:
  - json
  - re
  - sys
  - os
  - argparse
  - urllib
  - ipaddress
  - httpx
risk_level: low
simulation_hints: "此操作仅读取外部 URL 内容，不修改任何数据。"
---

## 技能概述

访问用户提供的 URL，提取正文内容并返回结构化文本，支持：
- **GitHub 仓库**：自动调用 GitHub API 获取 README（精准、无需渲染）
- **普通网页**：httpx 抓取 + HTML 标签清理，提取正文摘要

**安全限制（SSRF 防护）：**
- ❌ 不得访问内网 IP（10.x / 172.16-31.x / 192.168.x / 127.x / ::1）
- ❌ 不支持 file://、gopher://、ftp:// 等非 HTTP 协议
- ❌ 单次返回内容不超过 8000 字符（防 token 爆炸）
- ❌ 请求超时 15 秒，超时返回错误

---

## 工作流程

1. **参数校验**：校验 `url` 格式，仅允许 http/https 协议
2. **SSRF 防护**：解析主机名，拒绝私有 IP 段和回环地址
3. **内容获取**：
   - GitHub URL → 调用 GitHub REST API 获取 README
   - 其他 URL → httpx GET + 去除 HTML 标签
4. **截断输出**：限制 8000 字符，避免撑爆 token 预算

---

## 输出规范

**成功：**
```json
{
  "success": true,
  "url": "https://github.com/jackwener/opencli",
  "title": "opencli",
  "content": "# OpenCLI\n这是一个...",
  "source": "github_api"
}
```

**失败：**
```json
{
  "success": false,
  "url": "https://example.com",
  "error": "目标地址为私有 IP，拒绝访问（SSRF 防护）"
}
```

---

## 参考资源

| 路径 | 用途 |
|------|------|
| [`references/ssrf_policy.md`](references/ssrf_policy.md) | SSRF 防护规则说明 |
| [`scripts/web_fetch.py`](scripts/web_fetch.py) | 实际抓取脚本 |
