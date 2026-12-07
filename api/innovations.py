# -*- coding: utf-8 -*-
"""创新能力独立路由模块（APIRouter）：MCP 协议端点、声明核查、知识体检与缺口回放。"""
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from kb.health import cluster_gaps, detect_conflicts, health_score, replay_gap_query
from mcp_server.protocol import MCP_PROTOCOL_VERSION, TOOL_DEFINITIONS, YanjuMCPServer
from mcp_server.verifier import verify_claim


class VerifyClaimRequest(BaseModel):
    claim: str = Field(..., min_length=4, max_length=1200)
    collection: str = Field(default="", max_length=64)


class ReplayGapRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=400)


def create_innovations_router(
    *,
    get_library: Callable[[], Any],
    get_pipeline: Callable[[str], Any],
    get_gate: Callable[[], Any],
    get_default_cid: Callable[[], str],
    guard_collection: Callable[..., Any],
    gap_stats_data: Callable[[int, int], Dict],
    enforce_content: Callable[..., Any],
    enforce_guard: Callable[..., Any],
) -> APIRouter:
    router = APIRouter()

    mcp_server = YanjuMCPServer(
        get_library=get_library,
        get_pipeline=get_pipeline,
        get_gate=get_gate,
        default_collection_id=get_default_cid,
    )

    @router.get("/mcp/info")
    def mcp_info(_: None = Depends(enforce_content)) -> Dict[str, Any]:
        """返回 MCP 服务元信息与一键接入配置模板（不含任何密钥）。"""
        return {
            "enabled": True,
            "name": "yanju-mcp",
            "protocol_version": MCP_PROTOCOL_VERSION,
            "transports": ["stdio", "http"],
            "http_endpoint": "/mcp",
            "tools": [{"name": t["name"], "description": t["description"]}
                      for t in TOOL_DEFINITIONS],
            "stdio_config": {
                "mcpServers": {
                    "yanju": {
                        "command": "python",
                        "args": ["-m", "mcp_server"],
                    }
                }
            },
        }

    @router.post("/mcp")
    async def mcp_rpc(request: Request,
                      _: None = Depends(enforce_guard)) -> Response:
        """HTTP JSON-RPC 2.0 MCP 端点：供远程或本地 Agent 直接调用言据工具。"""
        import json
        try:
            payload = await request.json()
        except Exception:
            err = {"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "Parse error"}}
            return Response(content=json.dumps(err, ensure_ascii=False),
                            media_type="application/json", status_code=400)
        resp = mcp_server.handle_rpc(payload)
        if resp is None:
            return Response(status_code=204)
        return Response(content=json.dumps(resp, ensure_ascii=False),
                        media_type="application/json")

    @router.post("/verify-claim")
    def verify_claim_endpoint(req: VerifyClaimRequest, request: Request,
                              _: None = Depends(enforce_guard)) -> Dict[str, Any]:
        """校验单条声明是否符合指定知识库原文（supported / contradicted / unsupported）。"""
        cid = (req.collection or "").strip() or get_default_cid()
        if cid:
            guard_collection(cid, request, write=False)
        lib = get_library()
        searcher = lib.searcher(cid) if (lib and cid) else None
        out = verify_claim(req.claim, searcher, gate=get_gate())
        out["collection"] = cid
        return out

    @router.get("/collections/{cid}/health")
    def collection_health(cid: str, request: Request, days: int = 30,
                          _: None = Depends(enforce_content)) -> Dict[str, Any]:
        """知识库健康体检：跨文档冲突侦测 + 历史缺口盲区聚类 + 健康评分。"""
        guard_collection(cid, request, write=False)
        lib = get_library()
        docs = lib.list_documents(cid)
        chunks = lib._chunks(cid)
        entities = lib.wiki_entities(cid)
        failed = sum(1 for d in docs if (d.get("status") or "") == "failed")
        conflicts = detect_conflicts(docs, chunks, entities)
        gap_data = gap_stats_data(days, 60)
        gap_clusters = cluster_gaps(gap_data.get("recent") or [], limit=15)
        score = health_score(len(docs), failed, len(conflicts), len(gap_clusters))
        return {
            "collection_id": cid,
            "score": score,
            "documents": len(docs),
            "chunks": len(chunks),
            "entities": len(entities),
            "failed_documents": failed,
            "conflicts": conflicts,
            "conflict_count": len(conflicts),
            "gap_clusters": gap_clusters,
            "gap_count": len(gap_clusters),
        }

    @router.post("/collections/{cid}/health/replay")
    def collection_health_replay(cid: str, req: ReplayGapRequest, request: Request,
                                 _: None = Depends(enforce_guard)) -> Dict[str, Any]:
        """缺口一键回放自愈验证：在当前知识库重跑历史拒答问题，检查是否已覆盖。"""
        guard_collection(cid, request, write=False)
        pipe = get_pipeline(cid)
        out = replay_gap_query(req.query, pipe)
        out["collection_id"] = cid
        return out

    return router
