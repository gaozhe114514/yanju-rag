# -*- coding: utf-8 -*-
"""标准 MCP（Model Context Protocol）JSON-RPC 2.0 协议实现（零外部依赖）。

同一套 YanjuMCPServer 同时支撑：
1. stdio 模式（`python -m mcp_server`）：供 Claude Code / Claude Desktop / Cursor 本地挂载；
2. HTTP 模式（`POST /mcp`）：供远程 Agent 或局域网服务直接调用。

暴露 6 个面向「可信知识库」的工具：
- ask_verified:     带拒答闸门 + 图谱多跳 + 逐字引用校验的可信问答
- verify_claim:     核查外部 Agent 写的声明是否违背知识库原文
- search_kb:        混合检索 + 图谱多跳召回原始片段与出处
- list_collections: 列出当前可读知识库及统计
- read_wiki:        读取自动 Wiki 目录或页面详情（含真实原文来源）
- query_graph:      查询三层知识图谱（页面 / 实体 / 来源资料）
"""
import json
from typing import Any, Callable, Dict, List, Optional

from api.version import version_info
from kb.health import detect_conflicts

from .verifier import verify_claim

MCP_PROTOCOL_VERSION = "2024-11-05"

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "ask_verified",
        "description": (
            "向言据知识库提问并获取经过拒答闸门、图谱多跳检索与逐字引用校验的可信答案。"
            "每条结论均附带原文逐字 quote 与文档位置；若资料未覆盖则明确拒答，绝不编造。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要查证的问题"},
                "collection": {
                    "type": "string",
                    "description": "目标知识库 ID（留空则查询默认知识库）",
                },
            },
            "required": ["question"],
        },
    },
    {
        "name": "verify_claim",
        "description": (
            "事实核查工具：校验一段声明、文档段落或代码注释是否与知识库原文一致。"
            "返回 supported（有逐字依据）/ contradicted（与原文数值或规则冲突）/ unsupported（资料未覆盖）。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "claim": {"type": "string", "description": "待核查的陈述或结论"},
                "collection": {
                    "type": "string",
                    "description": "目标知识库 ID（留空则核查默认知识库）",
                },
            },
            "required": ["claim"],
        },
    },
    {
        "name": "search_kb",
        "description": "在指定知识库执行混合检索与图谱多跳展开，返回原始可引用片段、得分与证据路径。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索查询词或问题"},
                "collection": {"type": "string", "description": "目标知识库 ID（留空默认库）"},
                "top_k": {
                    "type": "integer",
                    "description": "返回最大片段数（1–10，默认 5）",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "list_collections",
        "description": "列出当前言据实例中可访问的知识库及其文档数、片段数和可见性。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_wiki",
        "description": "读取指定知识库的自动 Wiki 页面列表，或按 page_id / title 读取某页正文与真实来源片段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "collection": {"type": "string", "description": "知识库 ID（留空默认库）"},
                "page_id": {"type": "string", "description": "可选：指定 Wiki 页面 ID"},
                "title": {"type": "string", "description": "可选：按页面标题精确或模糊查找"},
            },
        },
    },
    {
        "name": "query_graph",
        "description": "查询知识库的三层知识图谱（Wiki 页面 — 实体 — 来源资料）及跨文档冲突摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "collection": {"type": "string", "description": "知识库 ID（留空默认库）"},
                "entity": {"type": "string", "description": "可选：按实体名筛选其 1 跳关联子图"},
                "include_conflicts": {
                    "type": "boolean",
                    "description": "是否同时附带跨文档冲突侦测结果",
                    "default": False,
                },
            },
        },
    },
]


class YanjuMCPServer:
    """将言据的 Library / Pipeline / Gate 适配为标准 MCP JSON-RPC 2.0 处理器。"""

    def __init__(
        self,
        get_library: Callable[[], Any],
        get_pipeline: Callable[[str], Any],
        get_gate: Callable[[], Any],
        default_collection_id: Callable[[], str],
    ):
        self._get_library = get_library
        self._get_pipeline = get_pipeline
        self._get_gate = get_gate
        self._default_cid = default_collection_id

    def _resolve_cid(self, collection: Optional[str]) -> str:
        cid = str(collection or "").strip()
        if cid:
            return cid
        return self._default_cid() or ""

    def _tool_list_collections(self, _args: Dict[str, Any]) -> Dict[str, Any]:
        lib = self._get_library()
        if lib is None:
            return {"collections": []}
        items = []
        for c in lib.list_collections():
            items.append({
                "id": c.get("id"),
                "name": c.get("name"),
                "description": c.get("description") or "",
                "visibility": c.get("visibility") or "private",
                "documents": int(c.get("documents") or 0),
                "chunks": int(c.get("chunks") or 0),
            })
        return {"default_collection": self._default_cid(), "collections": items}

    def _tool_search_kb(self, args: Dict[str, Any]) -> Dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("缺少参数 query")
        cid = self._resolve_cid(args.get("collection"))
        top_k = max(1, min(int(args.get("top_k") or 5), 10))
        lib = self._get_library()
        searcher = lib.searcher(cid) if (lib and cid) else None
        if searcher is None:
            return {"collection": cid, "hits": [], "evidence_path": {}}
        hits = list(searcher.search(query) or [])[:top_k]
        evidence_path = {}
        expander = getattr(searcher, "graph_expand", None)
        if callable(expander) and hits:
            exp = expander(query, hits)
            if exp and getattr(exp, "extra_hits", None):
                hits = list(exp.hits)
                evidence_path = dict(exp.evidence_path or {})
        out_hits = []
        for h in hits:
            ch = h.chunk
            out_hits.append({
                "chunk_id": ch.id,
                "title": ch.title,
                "score": round(float(h.score or 0.0), 4),
                "text": ch.text,
                "source_ref": ch.source_ref or {},
            })
        return {"collection": cid, "query": query, "hits": out_hits,
                "evidence_path": evidence_path}

    def _tool_ask_verified(self, args: Dict[str, Any]) -> Dict[str, Any]:
        question = str(args.get("question") or "").strip()
        if not question:
            raise ValueError("缺少参数 question")
        cid = self._resolve_cid(args.get("collection"))
        pipe = self._get_pipeline(cid)
        if pipe is None:
            return {
                "collection": cid,
                "refused": True,
                "answer": "",
                "reason": "empty_collection",
                "citations": [],
                "evidence_path": {},
            }
        res = pipe.answer(question)
        pool = res.context or res.hits
        by_id = {h.chunk.id: h.chunk for h in pool}
        citations = []
        for c in res.citations or []:
            ch = by_id.get(c.get("chunk_id") or "")
            citations.append({
                "chunk_id": c.get("chunk_id") or "",
                "quote": c.get("quote") or "",
                "document_title": ch.title if ch else "",
                "source_ref": ch.source_ref if ch else {},
            })
        return {
            "collection": cid,
            "refused": bool(res.refused),
            "answer": res.answer or "",
            "reason": res.reason or "",
            "verified": (not res.refused) and bool(citations),
            "citations": citations,
            "evidence_path": dict(getattr(res, "evidence_path", None) or {}),
            "attempts": int(res.attempts or 0),
        }

    def _tool_verify_claim(self, args: Dict[str, Any]) -> Dict[str, Any]:
        claim = str(args.get("claim") or "").strip()
        if not claim:
            raise ValueError("缺少参数 claim")
        cid = self._resolve_cid(args.get("collection"))
        lib = self._get_library()
        searcher = lib.searcher(cid) if (lib and cid) else None
        out = verify_claim(claim, searcher, gate=self._get_gate())
        out["collection"] = cid
        return out

    def _tool_read_wiki(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cid = self._resolve_cid(args.get("collection"))
        lib = self._get_library()
        if lib is None or not cid:
            return {"collection": cid, "pages": []}
        pages = lib.wiki_pages(cid)
        pid = str(args.get("page_id") or "").strip()
        title = str(args.get("title") or "").strip().lower()
        if pid or title:
            hit = None
            for p in pages:
                if pid and p.get("id") == pid:
                    hit = p
                    break
                if title and title in str(p.get("title") or "").lower():
                    hit = p
                    break
            if hit is None:
                return {"collection": cid, "found": False, "page": None}
            full = lib.wiki_page(cid, hit["id"]) or hit
            return {"collection": cid, "found": True, "page": full}
        brief = [{
            "id": p.get("id"),
            "title": p.get("title"),
            "kind": p.get("kind") or "概念",
            "folder": p.get("folder") or "",
            "summary": p.get("summary") or "",
            "source_count": len(p.get("source_chunk_ids") or []),
        } for p in pages]
        return {"collection": cid, "total": len(brief), "pages": brief}

    def _tool_query_graph(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cid = self._resolve_cid(args.get("collection"))
        lib = self._get_library()
        if lib is None or not cid:
            return {"collection": cid, "pages": [], "entities": [], "links": []}
        pages = lib.wiki_pages(cid)
        entities = lib.wiki_entities(cid)
        links = lib.wiki_links(cid)
        ent_q = str(args.get("entity") or "").strip().lower()
        if ent_q:
            entities = [
                e for e in entities
                if ent_q in str(e.get("name") or "").lower()
                or any(ent_q in str(a).lower() for a in (e.get("aliases") or []))
            ]
            ent_chunks = {c for e in entities for c in (e.get("source_chunk_ids") or [])}
            pages = [
                p for p in pages
                if any(c in ent_chunks for c in (p.get("source_chunk_ids") or []))
            ]
            kept = {p["id"] for p in pages}
            links = [l for l in links
                     if l.get("from_page_id") in kept or l.get("to_page_id") in kept]

        out: Dict[str, Any] = {
            "collection": cid,
            "page_count": len(pages),
            "entity_count": len(entities),
            "link_count": len(links),
            "entities": [{
                "id": e.get("id"),
                "name": e.get("name"),
                "kind": e.get("kind") or "概念",
                "summary": e.get("summary") or "",
                "source_chunk_ids": list(e.get("source_chunk_ids") or []),
            } for e in entities[:40]],
            "pages": [{
                "id": p.get("id"),
                "title": p.get("title"),
                "kind": p.get("kind") or "概念",
                "summary": p.get("summary") or "",
            } for p in pages[:40]],
            "links": list(links[:80]),
        }
        if args.get("include_conflicts"):
            docs = lib.list_documents(cid)
            chunks = lib._chunks(cid)
            out["conflicts"] = detect_conflicts(docs, chunks, lib.wiki_entities(cid))
        return out

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        handlers = {
            "ask_verified": self._tool_ask_verified,
            "verify_claim": self._tool_verify_claim,
            "search_kb": self._tool_search_kb,
            "list_collections": self._tool_list_collections,
            "read_wiki": self._tool_read_wiki,
            "query_graph": self._tool_query_graph,
        }
        fn = handlers.get(name)
        if fn is None:
            raise KeyError("未知工具：%s" % name)
        return fn(args)

    def handle_rpc(self, payload: Any) -> Optional[Dict[str, Any]]:
        """处理单条 JSON-RPC 2.0 请求；通知类请求（无 id）返回 None。"""
        if not isinstance(payload, dict):
            return {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = payload.get("id")
        method = str(payload.get("method") or "")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        # 通知类消息无需响应
        if req_id is None and method.startswith("notifications/"):
            return None

        def ok(result: Dict[str, Any]) -> Dict[str, Any]:
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        def err(code: int, message: str) -> Dict[str, Any]:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": code, "message": message}}

        if method == "initialize":
            ver = version_info().get("version") or "0.86.0"
            return ok({
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "yanju-mcp", "version": ver},
                "instructions": (
                    "言据可信知识库 MCP 服务：所有回答与声明核查均附带逐字原文依据；"
                    "若资料未覆盖会明确拒答或标注 unsupported。"
                ),
            })
        if method == "ping":
            return ok({})
        if method == "tools/list":
            return ok({"tools": TOOL_DEFINITIONS})
        if method == "tools/call":
            name = str(params.get("name") or "")
            args = params.get("arguments") or {}
            try:
                data = self.call_tool(name, args)
                return ok({
                    "content": [{
                        "type": "text",
                        "text": json.dumps(data, ensure_ascii=False, indent=2),
                    }],
                    "structuredContent": data,
                    "isError": False,
                })
            except KeyError as e:
                return err(-32602, str(e))
            except Exception as e:
                return ok({
                    "content": [{"type": "text", "text": "工具执行失败：%s" % e}],
                    "isError": True,
                })
        return err(-32601, "Method not found: %s" % method)
