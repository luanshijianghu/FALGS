"""
MCP Gateway — 统一 MCP 服务器生命周期管理

支持两种传输方式：
- STDIO：本地子进程型服务器（如 mcp-server-filesystem、自定义脚本）
- SSE：  远程 HTTP 服务器（Server-Sent Events 传输）

每个服务器维护一个长生命期 ClientSession，MCP 协议通过请求 ID 多路复用，天然支持并发工具调用。
Gateway 实例在应用启动时由 main.py lifespan 初始化，应用退出时 close() 清理所有连接。

外部通过 get_gateway() 获取全局实例；未初始化时返回 None，调用方需判空处理。
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import structlog
import yaml

logger = structlog.get_logger(__name__)

# 全局单例
_gateway_instance: Optional["MCPGateway"] = None


def get_gateway() -> Optional["MCPGateway"]:
    """获取全局 MCPGateway 实例（未初始化时返回 None）。"""
    return _gateway_instance


@dataclass
class MCPServerConfig:
    """单个 MCP 服务器的连接配置（对应 mcp_servers.yaml 的一条 server 记录）。"""
    name: str
    transport: str                              # "stdio" | "sse"
    enabled: bool = True
    # STDIO 专属
    command: str = ""
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # SSE 专属
    url: str = ""


class _ServerSession:
    """
    单个 MCP 服务器的长生命期连接。

    使用 contextlib.AsyncExitStack 管理嵌套的异步上下文管理器（stdio_client / sse_client
    + ClientSession），确保 close() 时按正确顺序退出。
    """

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self._session: Any = None               # mcp.client.session.ClientSession
        self._exit_stack = contextlib.AsyncExitStack()
        self.tools: list = []                   # mcp.types.Tool 列表，connect 后填充

    async def connect(self) -> None:
        """建立连接、初始化会话、拉取工具列表。失败时清理资源并重新抛出异常。"""
        try:
            if self.config.transport == "stdio":
                from mcp import StdioServerParameters
                from mcp.client.stdio import stdio_client

                params = StdioServerParameters(
                    command=self.config.command,
                    args=self.config.args,
                    env=self.config.env or None,
                )
                read, write = await self._exit_stack.enter_async_context(
                    stdio_client(params)
                )
            elif self.config.transport == "sse":
                from mcp.client.sse import sse_client

                read, write = await self._exit_stack.enter_async_context(
                    sse_client(self.config.url)
                )
            else:
                raise ValueError(f"不支持的 transport 类型: {self.config.transport}")

            from mcp.client.session import ClientSession

            self._session = await self._exit_stack.enter_async_context(
                ClientSession(read, write)
            )
            await self._session.initialize()

            result = await self._session.list_tools()
            self.tools = result.tools

            logger.info(
                "mcp.server_connected",
                server=self.config.name,
                transport=self.config.transport,
                tool_count=len(self.tools),
            )
        except Exception:
            await self._exit_stack.aclose()
            raise

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """调用工具。MCP ClientSession 内部通过请求 ID 多路复用，天然并发安全。"""
        if self._session is None:
            raise RuntimeError(
                f"MCP 服务器 '{self.config.name}' 尚未连接，无法调用工具"
            )
        return await self._session.call_tool(tool_name, arguments)

    async def close(self) -> None:
        """优雅关闭：退出所有上下文管理器，释放子进程/网络连接。"""
        await self._exit_stack.aclose()
        self._session = None
        logger.info("mcp.server_disconnected", server=self.config.name)


class MCPGateway:
    """
    MCP Gateway — 管理所有已配置的 MCP 服务器连接。

    生命周期：
        gateway = MCPGateway("mcp_servers.yaml")
        await gateway.initialize()      # 应用启动时
        ...
        tools = gateway.list_tools()    # 获取可用工具（server_name, mcp_tool) 元组列表
        result = await gateway.invoke_tool(server, tool, args)
        await gateway.close()           # 应用退出时

    配置文件不存在或 servers 为空列表时静默跳过（非致命）。
    单个服务器连接失败时记录警告并跳过该服务器，不影响其他服务器初始化。
    """

    def __init__(self, config_path: str | Path = "mcp_servers.yaml") -> None:
        self._config_path = Path(config_path)
        self._sessions: dict[str, _ServerSession] = {}

    async def initialize(self) -> None:
        """读取配置文件，连接所有启用的 MCP 服务器，注册为全局单例。"""
        global _gateway_instance

        if not self._config_path.exists():
            logger.info(
                "mcp.config_not_found",
                path=str(self._config_path),
                hint="mcp_servers.yaml 不存在，MCP 工具集成已跳过",
            )
            _gateway_instance = self
            return

        try:
            raw = yaml.safe_load(self._config_path.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(
                "mcp.config_parse_failed",
                path=str(self._config_path),
                error=str(e),
            )
            _gateway_instance = self
            return

        servers = (raw.get("servers", []) if isinstance(raw, dict) else []) or []

        for srv in servers:
            name = str(srv.get("name", "")).strip()
            if not name:
                continue

            config = MCPServerConfig(
                name=name,
                transport=str(srv.get("transport", "stdio")),
                enabled=bool(srv.get("enabled", True)),
                command=str(srv.get("command", "")),
                args=list(srv.get("args", [])),
                env=dict(srv.get("env", {})),
                url=str(srv.get("url", "")),
            )

            if not config.enabled:
                logger.info("mcp.server_disabled", server=name)
                continue

            session = _ServerSession(config)
            try:
                await session.connect()
                self._sessions[name] = session
            except Exception as e:
                logger.warning(
                    "mcp.server_skipped",
                    server=name,
                    reason=str(e),
                )

        _gateway_instance = self
        logger.info(
            "mcp.gateway_initialized",
            active_servers=list(self._sessions.keys()),
            total_configured=len(servers),
        )

    def list_tools(self, server_name: str | None = None) -> list[tuple[str, Any]]:
        """
        返回 (server_name, mcp_tool) 元组列表。

        Args:
            server_name: 指定服务器时只返回该服务器的工具；None 时返回所有服务器的工具。
        """
        if server_name:
            sess = self._sessions.get(server_name)
            return [(server_name, t) for t in sess.tools] if sess else []

        result: list[tuple[str, Any]] = []
        for sname, sess in self._sessions.items():
            for tool in sess.tools:
                result.append((sname, tool))
        return result

    async def invoke_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> Any:
        """
        调用指定 MCP 服务器上的工具。

        Raises:
            RuntimeError: 服务器不存在或未连接。
        """
        sess = self._sessions.get(server_name)
        if sess is None:
            raise RuntimeError(
                f"MCP 服务器 '{server_name}' 未连接，"
                f"可用服务器：{list(self._sessions.keys())}"
            )
        return await sess.call_tool(tool_name, arguments)

    def is_active(self) -> bool:
        """是否有至少一个已连接的 MCP 服务器。"""
        return bool(self._sessions)

    async def close(self) -> None:
        """关闭所有 MCP 服务器连接。"""
        for sess in self._sessions.values():
            try:
                await sess.close()
            except Exception as e:
                logger.warning(
                    "mcp.server_close_error",
                    server=sess.config.name,
                    error=str(e),
                )
        self._sessions.clear()
        logger.info("mcp.gateway_closed")
