# -*- coding: utf-8 -*-
"""言据原生 MCP Server：把可验证知识库暴露为任意 Agent 的防幻觉事实层。"""
from .protocol import MCP_PROTOCOL_VERSION, YanjuMCPServer
from .verifier import verify_claim

__all__ = ["MCP_PROTOCOL_VERSION", "YanjuMCPServer", "verify_claim"]
