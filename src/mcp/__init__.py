"""
MCP（Model Context Protocol）集成包

提供：
- MCPGateway：统一管理 STDIO / SSE MCP 服务器连接
- create_mcp_tools：将 MCP 工具适配为 LangChain StructuredTool 列表
- MicroNegotiationSession：子 Agent 预飞行协商（进程内 bulletin board）
"""
from src.mcp.gateway import MCPGateway, get_gateway

__all__ = ["MCPGateway", "get_gateway"]
