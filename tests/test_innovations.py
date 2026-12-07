# -*- coding: utf-8 -*-
"""四大创新能力单元测试：图谱多跳检索、知识冲突/缺口回放、声明核查、原生 MCP 协议与 API。"""
import unittest

from answer.gate import RefusalGate
from answer.pipeline import AnswerPipeline
from answer.providers import ExtractiveProvider
from kb.health import cluster_gaps, detect_conflicts, health_score, replay_gap_query
from kb.library import Library
from mcp_server.protocol import YanjuMCPServer
from mcp_server.verifier import verify_claim
from retrieval.graph_rag import expand_with_graph


def _make_sample_lib():
    lib = Library(store=None, embedder=None, mode="bm25")
    coll = lib.create_collection("测试制度库", "包含差旅与外派制度", visibility="shared")
    cid = coll["id"]
    d1 = lib.add_document(
        cid,
        "研发部员工出差住宿标准为 300 元/晚，餐饮补贴 100 元/天。外派项目按外派办法执行。",
        title="2024差旅制度",
    )
    d2 = lib.add_document(
        cid,
        "研发部员工住宿标准调整为 500 元/晚，餐饮补贴仍为 100 元/天，需在 7 个工作日内报销。",
        title="2026差旅补充",
    )
    d3 = lib.add_document(
        cid,
        "外派项目技术员工每月享有 1200 元外派津贴，差旅审批由交付总监周明终审。",
        title="外派办法",
    )
    chunks = lib._chunks(cid)
    by_doc = {}
    for ch in chunks:
        by_doc.setdefault(ch["document_id"], []).append(ch["id"])

    lib.replace_wiki_pages(cid, [
        {"id": "wp-1", "slug": "差旅", "title": "差旅制度", "kind": "制度",
         "summary": "住宿与报销标准", "body": "关联 [[外派办法]]",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d2["id"]],
         "source_doc_ids": [d1["id"], d2["id"]]},
        {"id": "wp-2", "slug": "外派", "title": "外派办法", "kind": "流程",
         "summary": "外派津贴与审批", "body": "关联 [[差旅制度]]",
         "source_chunk_ids": by_doc[d3["id"]], "source_doc_ids": [d3["id"]]},
    ], [])
    lib.rebuild_wiki_links(cid)
    lib.replace_wiki_entities(cid, [
        {"id": "ent-1", "name": "研发部", "kind": "部门", "aliases": [],
         "summary": "研发团队",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d2["id"]],
         "source_doc_ids": [d1["id"], d2["id"]]},
        {"id": "ent-2", "name": "外派项目", "kind": "制度", "aliases": ["外派"],
         "summary": "外派补贴与终审",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d3["id"]],
         "source_doc_ids": [d1["id"], d3["id"]]},
    ])
    return lib, cid, (d1, d2, d3)


class GraphMultiHopTest(unittest.TestCase):
    def test_expand_with_graph_brings_cross_doc_evidence(self):
        lib, cid, (d1, _d2, d3) = _make_sample_lib()
        searcher = lib.searcher(cid)
        # 仅给 1 条种子（落在 2024差旅制度），验证图谱多跳经由「外派项目」补回《外派办法》
        seed = [h for h in searcher.search("外派项目住宿标准") if (h.chunk.source_ref or {}).get("document_id") == d1["id"]][:1]
        self.assertEqual(len(seed), 1)
        exp = searcher.graph_expand("外派项目出差由谁终审？", seed)
        self.assertTrue(exp.evidence_path.get("used"))
        self.assertEqual(exp.evidence_path.get("hops"), 2)
        exp_doc_ids = {(h.chunk.source_ref or {}).get("document_id") for h in exp.hits}
        self.assertIn(d3["id"], exp_doc_ids)

    def test_pipeline_attaches_evidence_path(self):
        lib, cid, _docs = _make_sample_lib()
        searcher = lib.searcher(cid)
        pipe = AnswerPipeline(searcher, ExtractiveProvider(), gate=RefusalGate())
        res = pipe.answer("研发部外派项目由谁终审？")
        self.assertFalse(res.refused)
        self.assertIsInstance(res.evidence_path, dict)


class KnowledgeHealthTest(unittest.TestCase):
    def test_detect_numeric_conflict_across_docs(self):
        lib, cid, _docs = _make_sample_lib()
        conflicts = detect_conflicts(lib.list_documents(cid), lib._chunks(cid), lib.wiki_entities(cid))
        self.assertTrue(conflicts)
        numeric = [c for c in conflicts if c["kind"] == "numeric"]
        self.assertTrue(numeric)
        self.assertIn("300", numeric[0]["metric"])
        self.assertIn("500", numeric[0]["metric"])
        self.assertTrue(numeric[0]["left"]["quote"])
        self.assertTrue(numeric[0]["right"]["quote"])

    def test_detect_policy_conflict(self):
        docs = [{"id": "da", "title": "旧规"}, {"id": "db", "title": "新规"}]
        chunks = [
            {"id": "c1", "document_id": "da", "title": "旧规",
             "text": "默认知识库支持公开访问，外部访客免登录即可查阅。"},
            {"id": "c2", "document_id": "db", "title": "新规",
             "text": "默认知识库需要登录才能查阅，外部访客禁止访问。"},
        ]
        ents = [{"id": "e1", "name": "默认知识库", "source_chunk_ids": ["c1", "c2"]}]
        conflicts = detect_conflicts(docs, chunks, ents)
        self.assertTrue(any(c["kind"] == "policy" for c in conflicts))

    def test_cluster_gaps_and_replay_self_healing(self):
        lib, cid, _docs = _make_sample_lib()
        clusters = cluster_gaps([
            {"query": "外派津贴是多少钱", "ts": "2026-12-01T10:00:00Z", "reason": "low_score"},
            {"query": "外派津贴是多少", "ts": "2026-12-02T10:00:00Z", "reason": "low_score"},
            {"query": "太空电梯怎么造", "ts": "2026-12-03T10:00:00Z", "reason": "no_hits"},
        ])
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["count"], 2)

        pipe = AnswerPipeline(lib.searcher(cid), ExtractiveProvider(), gate=RefusalGate())
        healed = replay_gap_query("外派津贴是多少", pipe)
        self.assertTrue(healed["healed"])
        self.assertTrue(healed["citations"])

        still_missing = replay_gap_query("太空电梯怎么造", pipe)
        self.assertFalse(still_missing["healed"])
        self.assertGreater(health_score(3, 0, 1, 1), 50)


class VerifyClaimAndMCPTest(unittest.TestCase):
    def test_verify_claim_three_verdicts(self):
        lib, cid, _docs = _make_sample_lib()
        searcher = lib.searcher(cid)
        gate = RefusalGate()

        ok = verify_claim("外派项目技术员工每月享有 1200 元外派津贴", searcher, gate=gate)
        self.assertEqual(ok["verdict"], "supported")
        self.assertTrue(ok["evidence"])

        bad = verify_claim("外派项目技术员工每月享有 3000 元外派津贴", searcher, gate=gate)
        self.assertEqual(bad["verdict"], "contradicted")
        self.assertTrue(bad["contradictions"])

        miss = verify_claim("公司提供免费火星旅游补贴 9000 元", searcher, gate=gate)
        self.assertEqual(miss["verdict"], "unsupported")

    def test_mcp_jsonrpc_protocol_and_all_tools(self):
        lib, cid, _docs = _make_sample_lib()
        gate = RefusalGate()
        srv = YanjuMCPServer(
            get_library=lambda: lib,
            get_pipeline=lambda c: AnswerPipeline(lib.searcher(c), ExtractiveProvider(), gate=gate),
            get_gate=lambda: gate,
            default_collection_id=lambda: cid,
        )

        init = srv.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "yanju-mcp")
        self.assertIsNone(srv.handle_rpc({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        tools = srv.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertEqual(names, {
            "ask_verified", "verify_claim", "search_kb",
            "list_collections", "read_wiki", "query_graph",
        })

        for tool, args in [
            ("list_collections", {}),
            ("search_kb", {"query": "外派津贴"}),
            ("ask_verified", {"question": "外派津贴是多少"}),
            ("verify_claim", {"claim": "外派项目技术员工每月享有 1200 元外派津贴"}),
            ("read_wiki", {}),
            ("query_graph", {"entity": "外派", "include_conflicts": True}),
        ]:
            resp = srv.handle_rpc({
                "jsonrpc": "2.0", "id": 10, "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            })
            self.assertFalse(resp["result"]["isError"], msg=f"tool {tool} failed: {resp}")
            self.assertIn("structuredContent", resp["result"])


class InnovationsHttpApiTest(unittest.TestCase):
    def test_http_endpoints(self):
        try:
            from fastapi.testclient import TestClient
            from api import app as app_module
        except ImportError:
            self.skipTest("需要 fastapi 才能运行 HTTP 端点测试")

        with TestClient(app_module.app) as client:
            r_info = client.get("/mcp/info")
            self.assertEqual(r_info.status_code, 200)
            self.assertTrue(r_info.json()["enabled"])

            r_rpc = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            self.assertEqual(r_rpc.status_code, 200)
            self.assertEqual(len(r_rpc.json()["result"]["tools"]), 6)

            r_claim = client.post("/verify-claim", json={"claim": "默认知识库是言据内置的示例知识库"})
            self.assertEqual(r_claim.status_code, 200)
            self.assertIn(r_claim.json()["verdict"], ("supported", "unsupported", "contradicted"))

            cid = app_module._state.get("default_collection")
            r_health = client.get(f"/collections/{cid}/health")
            self.assertEqual(r_health.status_code, 200)
            self.assertIn("score", r_health.json())
            self.assertIn("conflicts", r_health.json())

            r_replay = client.post(f"/collections/{cid}/health/replay", json={"query": "默认知识库是什么"})
            self.assertEqual(r_replay.status_code, 200)
            self.assertIn("healed", r_replay.json())


if __name__ == "__main__":
    unittest.main()
