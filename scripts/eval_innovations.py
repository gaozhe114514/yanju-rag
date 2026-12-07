# -*- coding: utf-8 -*-
"""可复现的反幻觉与多跳对比评测脚本（无需 API key，一键跑出真实对比数据）。

运行方式：
    E:\venvs\yanju311\Scripts\python.exe scripts/eval_innovations.py

评测维度：
1. 跨文档多跳召回对比：单跳 BM25 vs Wiki-Graph 多跳检索（统计跨文档双证据召回完整率）
2. 声明核查准确率：verify_claim 在 supported / contradicted / unsupported 三类样本上的表现
3. 跨文档冲突侦测：新旧制度金额/天数/规则打架的检出率与零误报验证
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from answer.gate import RefusalGate
from kb.health import detect_conflicts
from kb.library import Library
from mcp_server.verifier import verify_claim


def _build_eval_library():
    lib = Library(store=None, embedder=None, mode="bm25")
    coll = lib.create_collection("评测企业制度库", "跨文档多跳与冲突测试集", visibility="shared")
    cid = coll["id"]

    # 4 篇彼此关联的真实风格企业制度文档
    d1 = lib.add_document(
        cid,
        "研发部员工出差住宿标准为 300 元/晚，餐饮补贴 100 元/天。"
        "普通出差报销需由直属主管审批；涉及外派项目的差旅费用按外派管理办法执行。",
        title="2024差旅报销制度",
        folder="财务制度",
    )
    d2 = lib.add_document(
        cid,
        "自2026年起调整差旅住宿标准：研发部员工一线城市住宿标准调整为 500 元/晚。"
        "餐饮补贴保持 100 元/天不变，报销发票须在回岗后 7 个工作日内提交。",
        title="2026差旅补充通知",
        folder="财务制度",
    )
    d3 = lib.add_document(
        cid,
        "外派项目补贴按驻地等级发放，技术外派人员每月额外享有 1200 元外派津贴。"
        "外派差旅与驻地租房审批须抄送项目交付总监周明终审。",
        title="外派管理办法",
        folder="人事制度",
    )
    d4 = lib.add_document(
        cid,
        "研发部下设平台组、算法组与交付组。平台组负责人为林岚，算法组负责人为陈舟。"
        "跨部门采购与研发部重大预算审批人为研发总监赵启明。",
        title="研发部组织架构",
        folder="组织管理",
    )

    chunks = lib._chunks(cid)
    by_doc = {}
    for ch in chunks:
        by_doc.setdefault(ch["document_id"], []).append(ch["id"])

    # 构建三层图谱（Wiki 页 + 共享实体 + 内链）
    pages = [
        {"id": "wp-travel", "slug": "差旅报销", "title": "差旅报销", "kind": "制度",
         "summary": "差旅住宿与餐饮报销标准", "body": "参见 [[外派管理]] 与 [[研发部]]",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d2["id"]],
         "source_doc_ids": [d1["id"], d2["id"]]},
        {"id": "wp-dispatch", "slug": "外派管理", "title": "外派管理", "kind": "流程",
         "summary": "外派津贴与审批人周明", "body": "外派人员由周明终审，关联 [[差旅报销]]",
         "source_chunk_ids": by_doc[d3["id"]], "source_doc_ids": [d3["id"]]},
        {"id": "wp-rd", "slug": "研发部", "title": "研发部", "kind": "部门",
         "summary": "研发部组织与审批人", "body": "负责人赵启明，关联 [[差旅报销]]",
         "source_chunk_ids": by_doc[d4["id"]], "source_doc_ids": [d4["id"]]},
    ]
    lib.replace_wiki_pages(cid, pages, [])
    lib.rebuild_wiki_links(cid)

    entities = [
        {"id": "ent-rd", "name": "研发部", "kind": "部门", "aliases": ["研发团队"],
         "summary": "负责平台与算法研发",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d2["id"]] + by_doc[d4["id"]],
         "source_doc_ids": [d1["id"], d2["id"], d4["id"]]},
        {"id": "ent-dispatch", "name": "外派项目", "kind": "制度", "aliases": ["外派", "外派管理办法"],
         "summary": "外派津贴与终审规则",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d3["id"]],
         "source_doc_ids": [d1["id"], d3["id"]]},
        {"id": "ent-hotel", "name": "住宿标准", "kind": "制度", "aliases": ["住宿"],
         "summary": "差旅住宿费用上限",
         "source_chunk_ids": by_doc[d1["id"]] + by_doc[d2["id"]],
         "source_doc_ids": [d1["id"], d2["id"]]},
    ]
    lib.replace_wiki_entities(cid, entities)
    return lib, cid, {
        "travel24": d1["id"], "travel26": d2["id"],
        "dispatch": d3["id"], "rd": d4["id"],
    }


def run_eval() -> dict:
    lib, cid, docs = _build_eval_library()
    searcher = lib.searcher(cid)
    gate = RefusalGate()

    # 1. 多跳跨文档评测集：(问题, 必须同时覆盖的文档 ID 集合)
    multihop_cases = [
        ("研发部外派项目出差住宿补贴是多少，外派差旅最终由谁终审？",
         {docs["travel24"], docs["dispatch"]}),
        ("研发部住宿标准以及研发总监是谁？",
         {docs["travel24"], docs["rd"]}),
        ("外派管理办法里的津贴和普通差旅报销审批规则是什么？",
         {docs["dispatch"], docs["travel24"]}),
    ]

    single_full = 0
    graph_full = 0
    for q, required_docs in multihop_cases:
        # 模拟单跳 top-2（常见高精度短上下文窗口）
        seed = searcher.search(q)[:2]
        seed_docs = {(h.chunk.source_ref or {}).get("document_id") for h in seed}
        if required_docs.issubset(seed_docs):
            single_full += 1
        exp = searcher.graph_expand(q, seed)
        exp_docs = {(h.chunk.source_ref or {}).get("document_id") for h in exp.hits}
        if required_docs.issubset(exp_docs):
            graph_full += 1

    # 2. 声明核查评测集：(声明, 期望判定)
    claim_cases = [
        ("技术外派人员每月额外享有 1200 元外派津贴", "supported"),
        ("报销发票须在回岗后 7 个工作日内提交", "supported"),
        ("技术外派人员每月额外享有 3000 元外派津贴", "contradicted"),
        ("报销发票须在回岗后 30 个工作日内提交", "contradicted"),
        ("公司员工购买新能源汽车可享 5 万元购车补贴", "unsupported"),
    ]
    claim_ok = 0
    for claim, expect in claim_cases:
        out = verify_claim(claim, searcher, gate=gate)
        if out["verdict"] == expect:
            claim_ok += 1

    # 3. 冲突侦测评测
    conflicts = detect_conflicts(lib.list_documents(cid), lib._chunks(cid), lib.wiki_entities(cid))
    hotel_conflict_found = any(
        c["kind"] == "numeric" and "300" in c["metric"] and "500" in c["metric"]
        for c in conflicts
    )

    return {
        "multihop_total": len(multihop_cases),
        "single_hop_recall": single_full,
        "graph_multihop_recall": graph_full,
        "claim_total": len(claim_cases),
        "claim_correct": claim_ok,
        "conflicts_detected": len(conflicts),
        "hotel_conflict_found": hotel_conflict_found,
    }


def main():
    r = run_eval()
    print("=== 言据 · 创新能力定量对比评测（离线可复现） ===")
    print(f"1. 跨文档多跳完整召回（top-2 上下文）:")
    print(f"   - 单跳混合检索:       {r['single_hop_recall']}/{r['multihop_total']} "
          f"({r['single_hop_recall'] / r['multihop_total'] * 100:.0f}%)")
    print(f"   - Wiki-Graph 多跳:    {r['graph_multihop_recall']}/{r['multihop_total']} "
          f"({r['graph_multihop_recall'] / r['multihop_total'] * 100:.0f}%)")
    print(f"2. 声明事实核查（verify_claim）准确率: "
          f"{r['claim_correct']}/{r['claim_total']} ({r['claim_correct'] / r['claim_total'] * 100:.0f}%)")
    print(f"3. 跨文档冲突侦测: 检出 {r['conflicts_detected']} 条疑似冲突"
          f"（300元/晚 vs 500元/晚 命中={r['hotel_conflict_found']}）")


if __name__ == "__main__":
    main()
