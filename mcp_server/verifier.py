# -*- coding: utf-8 -*-
"""声明核查器（verify_claim）：供外部 Agent 逐条核对结论是否符合知识库原文。

输出三态判定：
- supported:    知识库存在逐字原文支撑，且数值与规则极性均一致；
- contradicted: 知识库命中相关原文，但定量数值或规则极性与声明相悖；
- unsupported:  知识库未覆盖该声明或证据相关性不足，不可采信。
"""
import re
from typing import Dict, List, Optional

from kb.health import _POS_RULES, _extract_metrics, _jaccard, _keywords, _sentences


def _best_sentence(claim: str, chunk_text: str) -> str:
    """从命中片段里挑出与声明最相关的一句逐字原文（必定是原文子串）。"""
    c_kws = _keywords(claim)
    c_metrics = _extract_metrics(claim)
    c_units = {u for _, u in c_metrics}
    sents = _sentences(chunk_text)
    if not sents:
        return (chunk_text or "").strip()[:160]

    best = sents[0]
    best_score = -1.0
    for s in sents:
        score = _jaccard(c_kws, _keywords(s))
        s_units = {u for _, u in _extract_metrics(s)}
        if c_units and (c_units & s_units):
            score += 0.35
        if score > best_score:
            best_score = score
            best = s
    # 确保返回值能逐字命中 chunk_text
    if best in chunk_text:
        return best
    return (chunk_text or "").strip()[:160]


def verify_claim(claim: str, searcher, gate=None, top_k: int = 5) -> Dict:
    """在指定知识库检索器上核查单条声明，返回可审计的结构化证据包。"""
    text = " ".join(str(claim or "").split()).strip()
    if len(text) < 4:
        return {
            "claim": text,
            "verdict": "unsupported",
            "confidence": 0.0,
            "reason": "声明过短，无法核查",
            "evidence": [],
            "contradictions": [],
            "evidence_path": {},
        }
    if searcher is None:
        return {
            "claim": text,
            "verdict": "unsupported",
            "confidence": 0.0,
            "reason": "知识库为空或尚未就绪",
            "evidence": [],
            "contradictions": [],
            "evidence_path": {},
        }

    hits = list(searcher.search(text) or [])[:top_k]
    evidence_path: Dict = {}
    expander = getattr(searcher, "graph_expand", None)
    if callable(expander) and hits:
        try:
            exp = expander(text, hits)
            if exp and getattr(exp, "extra_hits", None):
                hits = list(exp.hits)
                evidence_path = dict(exp.evidence_path or {})
        except Exception:
            pass

    if not hits:
        return {
            "claim": text,
            "verdict": "unsupported",
            "confidence": 0.0,
            "reason": "知识库中未检索到与该声明相关的片段",
            "evidence": [],
            "contradictions": [],
            "evidence_path": evidence_path,
        }

    # 如果提供了拒答闸门且检索器启用了精排（绝对分数尺度），先看是否达到最低证据门槛
    if gate is not None and getattr(searcher, "reranker", None) is not None:
        dec = gate.check(text, hits[:top_k])
        if dec.refuse and dec.reason.startswith(("no_hits", "low_score")):
            return {
                "claim": text,
                "verdict": "unsupported",
                "confidence": round(min(0.35, float(hits[0].score or 0.0)), 3),
                "reason": "知识库最高召回分数低于证据门槛（%s）" % dec.reason,
                "evidence": [],
                "contradictions": [],
                "evidence_path": evidence_path,
            }

    c_kws = _keywords(text)
    c_metrics = _extract_metrics(text)
    c_unit_vals: Dict[str, set] = {}
    for v, u in c_metrics:
        c_unit_vals.setdefault(u, set()).add(v)

    contradictions: List[Dict] = []
    evidence: List[Dict] = []
    best_overlap = 0.0

    for h in hits[:6]:
        ch = h.chunk
        quote = _best_sentence(text, ch.text or "")
        sim = _jaccard(c_kws, _keywords(quote))
        # 对短句也计算关键词覆盖率（声明词有多少落在片段里）
        ch_kws = _keywords(ch.text or "")
        coverage = len(c_kws & ch_kws) / max(1, len(c_kws)) if c_kws else 0.0
        rel = max(sim, coverage * 0.85)
        if rel > best_overlap:
            best_overlap = rel

        ref = ch.source_ref or {}
        ev_item = {
            "chunk_id": ch.id,
            "document_id": ref.get("document_id") or "",
            "document_title": ref.get("document_title") or ch.title or "",
            "quote": quote,
            "score": round(float(h.score or 0.0), 4),
            "overlap": round(rel, 3),
            "source_ref": ref,
        }

        # 只有语境相关时才检查冲突，防止无关数字误报
        if rel >= 0.22:
            evidence.append(ev_item)
            # 1) 定量数值比对
            s_unit_vals: Dict[str, set] = {}
            for v, u in _extract_metrics(quote):
                s_unit_vals.setdefault(u, set()).add(v)
            for unit, claim_vals in c_unit_vals.items():
                if unit in s_unit_vals and not (claim_vals & s_unit_vals[unit]):
                    contradictions.append({
                        "kind": "numeric",
                        "detail": "声明为 %s，但原文《%s》写明为 %s" % (
                            sorted(claim_vals)[0] + unit,
                            ev_item["document_title"] or ch.id,
                            sorted(s_unit_vals[unit])[0] + unit,
                        ),
                        "chunk_id": ch.id,
                        "document_title": ev_item["document_title"],
                        "quote": quote,
                    })
            # 2) 规则极性比对
            for pos, neg in _POS_RULES:
                c_pos, c_neg = (pos in text), (neg in text)
                q_pos, q_neg = (pos in quote), (neg in quote)
                if (c_pos and not c_neg and q_neg and not q_pos) or (
                    c_neg and not c_pos and q_pos and not q_neg
                ):
                    contradictions.append({
                        "kind": "policy",
                        "detail": "声明表述与原文《%s》相反（%s vs %s）" % (
                            ev_item["document_title"] or ch.id,
                            pos if c_pos else neg,
                            neg if c_pos else pos,
                        ),
                        "chunk_id": ch.id,
                        "document_title": ev_item["document_title"],
                        "quote": quote,
                    })
                    break

    if contradictions:
        return {
            "claim": text,
            "verdict": "contradicted",
            "confidence": round(min(0.98, 0.55 + best_overlap * 0.45), 3),
            "reason": contradictions[0]["detail"],
            "evidence": evidence[:4],
            "contradictions": contradictions[:4],
            "evidence_path": evidence_path,
        }

    # 若声明包含定量数值，且命中片段里也逐字包含相同数值，给予高置信 supported
    numeric_matched = False
    if c_unit_vals and evidence:
        for ev in evidence:
            s_unit_vals = {}
            for v, u in _extract_metrics(ev["quote"]):
                s_unit_vals.setdefault(u, set()).add(v)
            if any(u in s_unit_vals and (vals & s_unit_vals[u])
                   for u, vals in c_unit_vals.items()):
                numeric_matched = True
                break

    if evidence and (best_overlap >= 0.34 or numeric_matched):
        return {
            "claim": text,
            "verdict": "supported",
            "confidence": round(min(0.96, max(best_overlap, 0.78 if numeric_matched else 0.0)), 3),
            "reason": "已在知识库原文中找到逐字一致依据",
            "evidence": evidence[:4],
            "contradictions": [],
            "evidence_path": evidence_path,
        }

    return {
        "claim": text,
        "verdict": "unsupported",
        "confidence": round(best_overlap, 3),
        "reason": "资料中未找到足以支撑该声明的直接原文依据",
        "evidence": evidence[:3],
        "contradictions": [],
        "evidence_path": evidence_path,
    }
