# -*- coding: utf-8 -*-
"""言据 MCP Server stdio 启动入口：`python -m mcp_server`。

支持直接在 Claude Code / Claude Desktop / Cursor 的 MCP 配置中挂载：
{
  "mcpServers": {
    "yanju": {
      "command": "E:/venvs/yanju311/Scripts/python.exe",
      "args": ["-m", "mcp_server"],
      "cwd": "E:/工程项目1"
    }
  }
}
"""
import json
import os
import sys

# 确保日志与启动信息绝不污染 stdout JSON-RPC 流
def _log(msg: str) -> None:
    sys.stderr.write("[yanju-mcp] %s\n" % msg)
    sys.stderr.flush()


def _build_local_server():
    from answer.gate import RefusalGate
    from answer.pipeline import AnswerPipeline
    from answer.providers import DeepSeekProvider, ExtractiveProvider
    from kb.defaults import ensure_default_library
    from kb.library import Library
    from kb.wiki import fallback_pages, generate_entities
    from retrieval.vector import BgeEmbedder

    from .protocol import YanjuMCPServer

    store = None
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if dsn:
        try:
            from db.store import Store
            store = Store(dsn)
            store.init_schema()
        except Exception as e:
            _log("PostgreSQL 连接失败，回退本地内存默认库：%s" % e)
            store = None

    mode = os.environ.get("KB_MODE", "bm25").strip() or "bm25"
    embedder = None
    if mode.startswith("hybrid"):
        try:
            embedder = BgeEmbedder(os.environ.get("KB_EMBED_MODEL", "BAAI/bge-small-zh-v1.5"))
        except Exception as e:
            _log("向量模型未就绪，降级 bm25：%s" % e)
            mode = "bm25"

    lib = Library(store=store, embedder=embedder, mode=mode)
    default_coll = ensure_default_library(lib)
    default_cid = (default_coll or {}).get("id") or ""
    if os.environ.get("DEEPSEEK_API_KEY", "").strip():
        provider = DeepSeekProvider(model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"))
    else:
        provider = ExtractiveProvider()

    if default_cid and not lib.wiki_pages(default_cid):
        docs = [lib.get_document(default_cid, d["id"])
                for d in lib.list_documents(default_cid)
                if d.get("status") == "completed"]
        docs = [d for d in docs if d]
        chunks = lib.collection_chunks(default_cid)
        pages = fallback_pages(default_cid, docs, chunks)
        if pages:
            lib.replace_wiki_pages(default_cid, pages, [])
            lib.rebuild_wiki_links(default_cid)
        if not lib.wiki_entities(default_cid):
            entities = generate_entities(
                provider, default_cid, docs, chunks,
                exclude_titles=[p.get("title") or "" for p in lib.wiki_pages(default_cid)])
            if entities:
                lib.replace_wiki_entities(default_cid, entities)
    gate = RefusalGate()

    def get_pipeline(cid: str):
        searcher = lib.searcher(cid)
        if searcher is None:
            return None
        return AnswerPipeline(searcher, provider, gate=gate, prompt_mode="doc")

    return YanjuMCPServer(
        get_library=lambda: lib,
        get_pipeline=get_pipeline,
        get_gate=lambda: gate,
        default_collection_id=lambda: default_cid,
    )


def main() -> None:
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    server = _build_local_server()
    _log("stdio MCP Server 已就绪（支持 ask_verified / verify_claim / search_kb / list_collections / read_wiki / query_graph）")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "Parse error"}}
        else:
            resp = server.handle_rpc(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
