# -*- coding: utf-8 -*-
"""言据 · 可复现全链路离线基准评测脚本（无需 LLM API Key）。

基于内置 18 篇公司知识库文档（49 个原文片段、18 页 Wiki、20 个实体），
使用本地真实 BAAI/bge-small-zh-v1.5 与 BAAI/bge-reranker-v2-m3 模型，
定量对比以下 6 项核心工程指标：
1. 单跳检索对比（36 题）：BM25 vs Hybrid(BM25+向量+RRF) vs Hybrid+Cross-Encoder 的 Recall@1 / Recall@3 / MRR@3 与 P50 耗时
2. 跨文档多跳召回（8 题，top-2 窗口）：单跳 Hybrid+CE vs Wiki-Graph 三层图谱 1–2 跳展开
3. 拒答闸门精度（36 正样本 + 12 库外负样本）：库外拒答率与库内误拒率
4. 声明事实核查 verify_claim（10 条）：supported / contradicted / unsupported 三态准确率
5. 引用逐字校验 verify_payload（10 条）：合法引用通过率与幻觉/篡改引用拦截率
6. 跨文档规则冲突侦测 detect_conflicts：新旧差旅住宿标准冲突检出验证

运行方式：
    E:\\venvs\\yanju311\\Scripts\\python.exe scripts/eval_benchmark.py
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Dict, List, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from answer.gate import RefusalGate
from answer.verify import verify_payload
from kb.defaults import ensure_company_library
from kb.health import detect_conflicts
from kb.library import Library
from mcp_server.verifier import verify_claim
from retrieval.rerank import CrossEncoderReranker
from retrieval.search import HybridSearcher
from retrieval.vector import BgeEmbedder


# 36 条单跳企业制度与研发规范查询（覆盖全部 18 篇公司文档，每篇 1 条常规 + 1 条口语/同义问法）
SINGLE_HOP_CASES: List[Tuple[str, str]] = [
    ("弹性上班打卡的时间窗口是几点到几点？", "员工考勤与工时制度"),
    ("早上忘打卡了几天内补卡，一个月最多补几次？", "员工考勤与工时制度"),
    ("司龄福利年假每满一年多几天，上限是多少？", "年假病假与各类假期规范"),
    ("今年没休完的年假最晚能顺延到什么时候？", "年假病假与各类假期规范"),
    ("新员工入职报到需要带哪些纸质或电子材料？", "新员工入职与试用期转正指南"),
    ("试用期转正述职和审批一般提前多久启动？", "新员工入职与试用期转正指南"),
    ("年度绩效考核等级怎么划分，强制分布比例是多少？", "绩效考核与晋升调薪办法"),
    ("员工申请晋升调薪需要满足什么绩效条件？", "绩效考核与晋升调薪办法"),
    ("正式员工提出离职需要提前多少天提交申请？", "离职交接与竞业保密说明"),
    ("离职交接清单包含哪些核心事项和竞业限制要求？", "离职交接与竞业保密说明"),
    ("2026年一线城市出差住宿报销标准是多少元每晚？", "差旅住宿与交通报销规范"),
    ("出差坐高铁可以买什么座次，餐补每天多少钱？", "差旅住宿与交通报销规范"),
    ("2025年旧版差旅住宿标准里一线城市是多少钱？", "差旅住宿标准2025旧版备忘"),
    ("旧版备忘里二线城市出差酒店上限规定是多少？", "差旅住宿标准2025旧版备忘"),
    ("日常费用报销发票抬头和提交时限有什么合规要求？", "日常费用报销与发票合规细则"),
    ("团建费和打车票报销时缺少明细附件怎么处理？", "日常费用报销与发票合规细则"),
    ("采购金额超过多少需要三家比价并走法务合同审批？", "采购申请与合同审批流程"),
    ("买软件服务或办公物资怎么发起采购申请？", "采购申请与合同审批流程"),
    ("新员工领用办公电脑和外设怎么申请，IT支持找谁？", "办公设备领用与IT支持指南"),
    ("电脑蓝屏或VPN连不上怎么提IT工单报修？", "办公设备领用与IT支持指南"),
    ("会议室预订超过多久未签到会自动释放？", "会议室预订与高效会议公约"),
    ("开跨部门评审会前需要提前多久发议程和会后纪要？", "会议室预订与高效会议公约"),
    ("代码合入主干前需要几人CR评审，Git分支怎么命名？", "代码评审与Git分支管理规范"),
    ("提PR时单次代码变更行数建议控制在多少行以内？", "代码评审与Git分支管理规范"),
    ("后端REST接口错误码和分页响应字段怎么设计？", "后端接口设计与错误码规范"),
    ("接口幂等性和限流返回什么HTTP状态码？", "后端接口设计与错误码规范"),
    ("每周常规版本发布窗口是哪几天，什么时候封版？", "版本发布窗口与灰度回滚流程"),
    ("上线灰度放量比例和触发自动回滚的条件是什么？", "版本发布窗口与灰度回滚流程"),
    ("P0级灾难故障首次响应时间和目标止损MTTR是多少？", "线上故障分级与应急响应SLA"),
    ("线上出了严重事故后复盘报告COE要在多久内输出？", "线上故障分级与应急响应SLA"),
    ("企业数据安全分为哪四个级别，密钥能不能提交进Git？", "企业信息安全与数据分级制度"),
    ("L3和L4级客户敏感数据能不能粘贴到公网AI工具里？", "企业信息安全与数据分级制度"),
    ("企业版客户提交紧急工单的首次响应SLA是多久？", "客户工单分级与技术支持SLA"),
    ("客户报修问题什么情况下从一线升级到研发三线？", "客户工单分级与技术支持SLA"),
    ("季度产品路线图用什么优先级排序方法，技术债预留多少资源？", "产品需求评审与季度路线图流程"),
    ("季度中途临时插队高优需求要遵循什么变更原则？", "产品需求评审与季度路线图流程"),
]

# 8 条跨文档多跳查询（同时需要 2 篇文档的联合证据）
MULTI_HOP_CASES: List[Tuple[str, Set[str]]] = [
    ("周五封版后发生P0级线上故障，紧急热修审批和响应MTTR分别是多少？",
     {"版本发布窗口与灰度回滚流程", "线上故障分级与应急响应SLA"}),
    ("把敏感密钥误提交到Git仓库违反了数据安全制度，代码评审规范怎么防范？",
     {"企业信息安全与数据分级制度", "代码评审与Git分支管理规范"}),
    ("新员工入职后需要领用办公电脑和配置VPN，入职和IT支持指南怎么配合？",
     {"新员工入职与试用期转正指南", "办公设备领用与IT支持指南"}),
    ("新员工刚入职满三个月能不能休年假，入职转正和年假规范怎么衔接？",
     {"新员工入职与试用期转正指南", "年假病假与各类假期规范"}),
    ("核心协作在岗时段开跨部门会议，考勤制度和会议室公约各有什么要求？",
     {"员工考勤与工时制度", "会议室预订与高效会议公约"}),
    ("客户提出紧急高频工单诉求，客户支持SLA和季度产品路线图怎么联动？",
     {"客户工单分级与技术支持SLA", "产品需求评审与季度路线图流程"}),
    ("出差回岗后提交酒店和餐补发票，差旅规范与日常费用发票细则有什么要求？",
     {"差旅住宿与交通报销规范", "日常费用报销与发票合规细则"}),
    ("2026新版与2025旧版差旅住宿标准在一线城市金额上有什么变化？",
     {"差旅住宿与交通报销规范", "差旅住宿标准2025旧版备忘"}),
]

# 12 条库外负样本（公司知识库中完全未覆盖的问题，应由拒答闸门拦截）
OUT_OF_KB_CASES: List[str] = [
    "今天郑州的天气和空气质量指数是多少？",
    "特斯拉2026款Model Y后轮驱动版官方售价多少钱？",
    "红烧肉怎么炖才能肥而不腻？",
    "公司员工食堂午饭几点开餐，晚饭有没有补贴？",
    "我们公司在纳斯达克或港交所的股票代码是多少？",
    "请告诉我2026年世界杯决赛的最终比分。",
    "郑州地铁1号线末班车晚上几点发车？",
    "Python里的GIL全局解释器锁在3.13版本怎么关闭？",
    "公司给员工买的商业补充医疗保险保额是多少万元？",
    "新能源汽车充电桩在公司地下车库每度电收费多少？",
    "请推荐三部豆瓣评分9分以上的科幻电影。",
    "明天美元兑人民币的银行中间价汇率是多少？",
]

# 10 条声明事实核查评测（4 supported + 3 contradicted + 3 unsupported）
CLAIM_CASES: List[Tuple[str, str]] = [
    ("忘记打卡须在 3 个工作日内在 OA 系统提交补卡申请，每人每月最多补卡 3 次", "supported"),
    ("常规发布窗口为每周二、周四 14:00 – 17:00，周五 16:00 后实行全线封版", "supported"),
    ("P0 级灾难故障要求 5 分钟内首次响应，目标止损 MTTR 为 30 分钟内", "supported"),
    ("单季度排期资源预留 20% 给技术架构演进、稳定性治理与紧急客户定制", "supported"),
    ("忘记打卡须在 15 个工作日内提交补卡申请，每人每月最多补卡 10 次", "contradicted"),
    ("P0 级灾难故障要求 60 分钟内首次响应，目标止损 MTTR 为 240 分钟内", "contradicted"),
    ("常规发布窗口为每周五 18:00 后集中上线，单季度技术债预留 50% 资源", "contradicted"),
    ("公司员工购买新能源汽车可享受每人 5 万元免息购车补贴", "unsupported"),
    ("公司地下停车场新能源充电桩按每度电 0.5 元向员工收取费用", "unsupported"),
    ("公司健身房每天早上 6 点开放并免费提供私教课程", "unsupported"),
]


def _doc_title(hit) -> str:
    ref = hit.chunk.source_ref or {}
    return str(ref.get("document_title") or hit.chunk.title or "")


def _eval_retriever(searcher: HybridSearcher, cases: Sequence[Tuple[str, str]]) -> Dict:
    r1 = r3 = 0
    rr_sum = 0.0
    latencies: List[float] = []
    top_scores: List[float] = []
    for q, target_title in cases:
        t0 = time.perf_counter()
        hits = searcher.search(q)
        latencies.append((time.perf_counter() - t0) * 1000.0)
        if hits:
            top_scores.append(float(hits[0].score))
        titles = [_doc_title(h) for h in hits[:3]]
        if titles and titles[0] == target_title:
            r1 += 1
        if target_title in titles:
            r3 += 1
            rank = titles.index(target_title) + 1
            rr_sum += 1.0 / rank
    n = len(cases)
    return {
        "total": n,
        "recall_at_1": round(r1 / n * 100, 1),
        "recall_at_3": round(r3 / n * 100, 1),
        "mrr_at_3": round(rr_sum / n, 3),
        "p50_ms": round(statistics.median(latencies), 1),
        "p95_ms": round(sorted(latencies)[int(len(latencies) * 0.95) - 1], 1),
        "top_scores": top_scores,
    }


def _eval_citation_verifier(hits) -> Dict:
    valid_ok = 0
    invalid_blocked = 0
    sample_hits = hits[:5]
    for h in sample_hits:
        snippet = h.chunk.text.strip()[:32]
        payload = {
            "refused": False,
            "answer": "根据原文规定：" + snippet,
            "citations": [{"chunk_id": h.chunk.id, "quote": snippet}],
        }
        if not verify_payload(payload, sample_hits):
            valid_ok += 1

    bad_payloads = [
        # 1. 编造不存在的原文句子
        {"refused": False, "answer": "一线城市住宿标准为 1800 元/晚",
         "citations": [{"chunk_id": sample_hits[0].chunk.id, "quote": "一线城市住宿标准为 1800 元/晚"}]},
        # 2. 缺失 citations
        {"refused": False, "answer": "可以报销", "citations": []},
        # 3. 过短引用（不足 6 字）
        {"refused": False, "answer": "按规定执行",
         "citations": [{"chunk_id": sample_hits[0].chunk.id, "quote": "规定"}]},
        # 4. chunk_id 不在候选集中
        {"refused": False, "answer": "按规定执行",
         "citations": [{"chunk_id": "fake-chunk-999", "quote": sample_hits[0].chunk.text.strip()[:20]}]},
        # 5. 篡改数字（把原文里真实数字改掉）
        {"refused": False, "answer": "改写后的数字",
         "citations": [{"chunk_id": sample_hits[0].chunk.id,
                        "quote": sample_hits[0].chunk.text.strip()[:12] + "99999元"}]},
    ]
    for bp in bad_payloads:
        if verify_payload(bp, sample_hits):
            invalid_blocked += 1

    return {
        "valid_pass": valid_ok,
        "valid_total": len(sample_hits),
        "hallucination_blocked": invalid_blocked,
        "hallucination_total": len(bad_payloads),
    }


def run_benchmark(use_models: bool = True) -> Dict:
    lib = Library(store=None, embedder=None, mode="bm25")
    coll = ensure_company_library(lib)
    assert coll is not None, "未能初始化公司知识库"
    cid = coll["id"]
    bm25_searcher = lib.searcher(cid)
    chunks = bm25_searcher.chunks

    results: Dict = {
        "corpus": {
            "documents": len(lib.list_documents(cid)),
            "chunks": len(chunks),
            "wiki_pages": len(lib.wiki_pages(cid)),
            "wiki_entities": len(lib.wiki_entities(cid)),
        },
        "retrieval": {},
    }

    # 1. BM25 基线
    bm25_only = HybridSearcher(chunks, embedder=None, reranker=None, k_final=5)
    results["retrieval"]["bm25"] = _eval_retriever(bm25_only, SINGLE_HOP_CASES)

    active_searcher = bm25_searcher
    if use_models:
        embedder = BgeEmbedder(model_name="BAAI/bge-small-zh-v1.5")
        hybrid = HybridSearcher(chunks, embedder=embedder, reranker=None, k_fuse=15, k_final=5)
        results["retrieval"]["hybrid_rrf"] = _eval_retriever(hybrid, SINGLE_HOP_CASES)

        reranker = CrossEncoderReranker([c.text for c in chunks], model_name="BAAI/bge-reranker-v2-m3")
        hybrid_ce = HybridSearcher(chunks, embedder=embedder, reranker=reranker, k_fuse=10, k_final=5)
        results["retrieval"]["hybrid_ce"] = _eval_retriever(hybrid_ce, SINGLE_HOP_CASES)
        active_searcher = hybrid_ce

    # 2. 跨文档多跳对比（top-2 短上下文窗口）
    single_full = 0
    graph_full = 0
    for q, req_titles in MULTI_HOP_CASES:
        seed = active_searcher.search(q)[:2]
        seed_titles = {_doc_title(h) for h in seed}
        if req_titles.issubset(seed_titles):
            single_full += 1
        exp = bm25_searcher.graph_expand(q, seed)
        exp_titles = {_doc_title(h) for h in exp.hits}
        if req_titles.issubset(exp_titles):
            graph_full += 1
    results["multihop"] = {
        "total": len(MULTI_HOP_CASES),
        "single_hop_full": single_full,
        "single_hop_pct": round(single_full / len(MULTI_HOP_CASES) * 100, 1),
        "graph_multihop_full": graph_full,
        "graph_multihop_pct": round(graph_full / len(MULTI_HOP_CASES) * 100, 1),
    }

    # 3. 拒答闸门精度（使用生产模式阈值）
    if use_models:
        gate = RefusalGate(min_score=0.25, min_margin=0.0)
        in_scores = results["retrieval"]["hybrid_ce"]["top_scores"]
        false_refuse = sum(1 for s in in_scores if s < gate.min_score)
        out_refused = 0
        for q in OUT_OF_KB_CASES:
            hits = active_searcher.search(q)
            if gate.check(q, hits).refuse:
                out_refused += 1
        results["refusal_gate"] = {
            "threshold": gate.min_score,
            "out_of_kb_refused": out_refused,
            "out_of_kb_total": len(OUT_OF_KB_CASES),
            "out_of_kb_pct": round(out_refused / len(OUT_OF_KB_CASES) * 100, 1),
            "in_kb_false_refuse": false_refuse,
            "in_kb_total": len(in_scores),
            "in_kb_false_refuse_pct": round(false_refuse / max(1, len(in_scores)) * 100, 1),
        }

    # 4. 声明事实核查 verify_claim
    claim_gate = RefusalGate(min_score=0.25 if use_models else 0.0)
    claim_ok = 0
    claim_detail = []
    for claim, expect in CLAIM_CASES:
        out = verify_claim(claim, active_searcher, gate=claim_gate)
        ok = out["verdict"] == expect
        if ok:
            claim_ok += 1
        claim_detail.append({"claim": claim[:24], "expect": expect, "got": out["verdict"], "ok": ok})
    results["verify_claim"] = {
        "correct": claim_ok,
        "total": len(CLAIM_CASES),
        "accuracy_pct": round(claim_ok / len(CLAIM_CASES) * 100, 1),
        "details": claim_detail,
    }

    # 5. 引用逐字校验防幻觉拦截
    sample_hits = active_searcher.search(SINGLE_HOP_CASES[0][0])
    results["citation_verify"] = _eval_citation_verifier(sample_hits)

    # 6. 跨文档冲突侦测
    conflicts = detect_conflicts(lib.list_documents(cid), lib._chunks(cid), lib.wiki_entities(cid))
    results["conflicts"] = {
        "total_detected": len(conflicts),
        "hotel_conflict_hit": any(
            c["kind"] == "numeric" and ("300" in c["metric"] or "500" in c["metric"] or "600" in c["metric"])
            for c in conflicts
        ),
    }

    # 清理大数组，方便打印 JSON
    for k in results["retrieval"]:
        results["retrieval"][k].pop("top_scores", None)
    return results


def main():
    parser = argparse.ArgumentParser(description="言据离线基准评测")
    parser.add_argument("--fast", action="store_true", help="仅跑 BM25（跳过向量与 Cross-Encoder 模型）")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出完整结果")
    args = parser.parse_args()

    r = run_benchmark(use_models=not args.fast)
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return

    c = r["corpus"]
    print(f"=== 言据 · 企业知识库全链路基准评测（{c['documents']} 篇文档 / {c['chunks']} 片段 / {c['wiki_pages']} Wiki 页 / {c['wiki_entities']} 实体） ===")
    print("\n1. 单跳检索对比（36 题，含标准问法与口语同义改写）：")
    for name, m in r["retrieval"].items():
        print(f"   - {name:12s} | Recall@1={m['recall_at_1']:5.1f}% | Recall@3={m['recall_at_3']:5.1f}% | MRR@3={m['mrr_at_3']:.3f} | P50={m['p50_ms']:6.1f}ms")
    mh = r["multihop"]
    print(f"\n2. 跨文档多跳完整召回（{mh['total']} 题，top-2 窗口）：")
    print(f"   - 单跳检索:        {mh['single_hop_full']}/{mh['total']} ({mh['single_hop_pct']}%)")
    print(f"   - Wiki-Graph 多跳: {mh['graph_multihop_full']}/{mh['total']} ({mh['graph_multihop_pct']}%)")
    if "refusal_gate" in r:
        rg = r["refusal_gate"]
        print(f"\n3. 拒答闸门（阈值 {rg['threshold']}）：")
        print(f"   - 库外负样本拒答率: {rg['out_of_kb_refused']}/{rg['out_of_kb_total']} ({rg['out_of_kb_pct']}%)")
        print(f"   - 库内正样本误拒率: {rg['in_kb_false_refuse']}/{rg['in_kb_total']} ({rg['in_kb_false_refuse_pct']}%)")
    vc = r["verify_claim"]
    print(f"\n4. 声明事实核查 verify_claim: {vc['correct']}/{vc['total']} ({vc['accuracy_pct']}%)")
    for d in vc["details"]:
        if not d["ok"]:
            print(f"     [miss] {d['claim']}... expect={d['expect']} got={d['got']}")
    cv = r["citation_verify"]
    print(f"\n5. 引用逐字校验: 合法通过 {cv['valid_pass']}/{cv['valid_total']} | 幻觉/篡改拦截 {cv['hallucination_blocked']}/{cv['hallucination_total']}")
    cf = r["conflicts"]
    print(f"\n6. 跨文档冲突侦测: 检出 {cf['total_detected']} 组冲突（新旧差旅住宿标准命中={cf['hotel_conflict_hit']}）")


if __name__ == "__main__":
    main()
