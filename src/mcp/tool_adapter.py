"""
MCP Tool Adapter — 将 MCP 工具转换为 LangChain StructuredTool

转换规则：
- tool_name：mcp_{server_name}__{original_name}（双下划线分隔，避免与业务工具冲突）
- description：[MCP:{server_name}] {original_description}
- inputSchema（JSON Schema）→ 动态 Pydantic BaseModel（供 LLM 工具绑定）
- 调用时通过 MCPGateway 转发，返回文本化的工具结果

注意：MCP 工具对 LLM 来说与普通 LangChain 工具无异，可直接用于 model.bind_tools()。
工厂函数使用闭包隔离各工具的 server/tool 参数，避免循环变量捕获问题。
"""
from __future__ import annotations

from typing import Any, Optional

import structlog
from langchain_core.tools import StructuredTool
from pydantic import Field, create_model

from src.mcp.gateway import MCPGateway

logger = structlog.get_logger(__name__)

# MCP JSON Schema 基础类型 → Python 类型映射
_TYPE_MAP: dict[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _build_input_model(schema: dict, model_name: str) -> type:
    """
    将 MCP tool.inputSchema（JSON Schema 子集）转换为动态 Pydantic BaseModel。

    支持：基本类型属性、required 字段（非 Optional）、description 注释。
    不支持：$ref、allOf/oneOf、嵌套 object schema（统一降级为 dict）。
    若 schema 无任何属性，生成含 arguments(Optional[dict]) 的兜底模型。
    """
    props: dict = schema.get("properties", {})
    required_set: set[str] = set(schema.get("required", []))

    field_defs: dict[str, Any] = {}
    for prop_name, prop_schema in props.items():
        raw_type = prop_schema.get("type", "string")
        py_type = _TYPE_MAP.get(raw_type, str)
        desc = prop_schema.get("description", "")

        if prop_name in required_set:
            field_defs[prop_name] = (py_type, Field(..., description=desc))
        else:
            field_defs[prop_name] = (
                Optional[py_type],
                Field(None, description=desc),
            )

    if not field_defs:
        # 兜底：允许传任意 key-value，避免 schema 为空时 StructuredTool 报错
        field_defs["arguments"] = (
            Optional[dict],
            Field(None, description="工具参数（key-value 字典）"),
        )

    return create_model(model_name, **field_defs)  # type: ignore[call-overload]


def _make_tool_coroutine(
    gateway: MCPGateway,
    server_name: str,
    tool_name: str,
):
    """
    工厂函数：为单个 MCP 工具生成协程，通过工厂参数隔离闭包变量，
    避免 for 循环中直接定义 async def 时的变量捕获陷阱。
    """

    async def _coroutine(**kwargs: Any) -> str:
        # 过滤掉 None 值的可选参数，避免发送多余字段给 MCP 服务器
        clean_args = {k: v for k, v in kwargs.items() if v is not None}
        try:
            result = await gateway.invoke_tool(server_name, tool_name, clean_args)
        except Exception as e:
            logger.warning(
                "mcp_tool.call_failed",
                server=server_name,
                tool=tool_name,
                error=str(e),
            )
            return f"[MCP 工具调用失败] {server_name}/{tool_name}: {e}"

        # 解析 MCP CallToolResult.content（TextContent / ImageContent / EmbeddedResource）
        if hasattr(result, "content"):
            parts = result.content
            if isinstance(parts, list):
                text_parts = []
                for p in parts:
                    if hasattr(p, "text"):
                        text_parts.append(p.text)
                    else:
                        text_parts.append(str(p))
                return "\n".join(text_parts)
            return str(parts)

        return str(result)

    return _coroutine


def create_mcp_tools(
    gateway: MCPGateway,
    allowed_servers: list[str] | None = None,
) -> list[StructuredTool]:
    """
    遍历 Gateway 中已连接服务器的工具，生成 LangChain StructuredTool 列表。

    Args:
        allowed_servers: MCP 服务器白名单。None=全部；[]=禁用；["name"]=白名单过滤。

    返回空列表的情况：
    - Gateway 未初始化（None）
    - 无已连接服务器
    - 所有服务器工具均为空（或被白名单过滤后为空）

    工具命名：mcp_{server_name}__{tool_name}（双下划线分隔）
    """
    if gateway is None:
        return []

    tools: list[StructuredTool] = []

    for server_name, mcp_tool in gateway.list_tools():
        # 白名单过滤：allowed_servers=None 时全部通过
        if allowed_servers is not None and server_name not in allowed_servers:
            continue
        safe_server = server_name.replace("-", "_")
        safe_tool = mcp_tool.name.replace("-", "_")
        lc_name = f"mcp_{safe_server}__{safe_tool}"

        description = (
            f"[MCP:{server_name}] {mcp_tool.description or mcp_tool.name}"
        )

        input_schema = getattr(mcp_tool, "inputSchema", {}) or {}
        pydantic_model = _build_input_model(
            input_schema,
            model_name=f"_MCPInput_{safe_server}_{safe_tool}",
        )

        coroutine = _make_tool_coroutine(gateway, server_name, mcp_tool.name)

        tool = StructuredTool.from_function(
            coroutine=coroutine,
            name=lc_name,
            description=description,
            args_schema=pydantic_model,
        )
        tools.append(tool)
        logger.debug(
            "mcp_tool.adapted",
            lc_name=lc_name,
            server=server_name,
            original_name=mcp_tool.name,
        )

    if tools:
        logger.info("mcp_tools.created", count=len(tools))

    return tools
