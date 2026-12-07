# -*- coding: utf-8 -*-
"""Wiki-Graph 引导的多跳可验证检索（Graph-Guided Verifiable Multi-Hop RAG）。

设计原则：
1. 轻量确定性：完全基于已构建的三层图谱（Wiki 页面 — 实体 — 原文片段），
   毫秒级在内存完成 1–2 跳展开，不额外消耗 LLM Token。
2. 原文落锚：图谱只负责「找路」，扩出来的依然是真实原文 Chunk，后续仍强制
   走拒答闸门与逐字引用校验，绝不拿摘要替代原文。
3. 证据可解释：输出结构化 evidence_path（种子文档 → 实体/Wiki 桥梁 → 跨文档
   补充证据），供前端与 MCP 客户端直接展示和回跳原文。
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .chunk import Chunk
from .search import SearchHit
from .tokenize import tokenize


@dataclass
class GraphExpansion:
    hits: List[SearchHit]
    extra_hits: List[SearchHit] = field(default_factory=list)
    evidence_path: Dict = field(default_factory=dict)


def _doc_id_of(chunk: Chunk) -> str:
    ref = chunk.source_ref or {}
    return str(ref.get("document_id") or "")


def _doc_title_of(chunk: Chunk) -> str:
    ref = chunk.source_ref or {}
    return str(ref.get("document_title") or chunk.title or chunk.id)


def _query_overlap(q_tokens: Set[str], text: str) -> float:
    if not q_tokens or not text:
        return 0.0
    t_tokens = set(tokenize(text))
    if not t_tokens:
        return 0.0
    inter = len(q_tokens & t_tokens)
    return inter / max(1, min(len(q_tokens), 12))


def expand_with_graph(
    query: str,
    seed_hits: Sequence[SearchHit],
    all_chunks: Sequence[Chunk],
    wiki_pages: Sequence[Dict],
    wiki_entities: Sequence[Dict],
    wiki_links: Sequence[Dict],
    max_extra: int = 3,
    max_extra_chars: int = 4200,
) -> GraphExpansion:
    """基于三层知识图谱做 1–2 跳跨文档证据展开。

    召回逻辑：
    - Hop 1：混合检索命中的 seed_hits；
    - 桥梁匹配：从 seed_hits 所属的 chunk / document 以及 query 中直接提到的
      实体名/别名定位种子实体与种子 Wiki 页面；
    - Hop 2：沿着「实体 → 关联 chunk」、「Wiki 页面 ↔ 关联页面（links）→ 关联 chunk」
      找出尚未出现在 seed_hits 中的跨文档原文片段，按查询相关性 + 桥接权重排序精选。
    """
    seeds = list(seed_hits or [])
    if not seeds or not all_chunks or (not wiki_entities and not wiki_pages):
        return GraphExpansion(hits=seeds, extra_hits=[], evidence_path={})

    chunk_by_id: Dict[str, Chunk] = {c.id: c for c in all_chunks}
    seed_ids: Set[str] = {h.chunk.id for h in seeds}
    seed_doc_ids: Set[str] = {_doc_id_of(h.chunk) for h in seeds if _doc_id_of(h.chunk)}
    seed_doc_titles: List[str] = []
    for h in seeds:
        t = _doc_title_of(h.chunk)
        if t and t not in seed_doc_titles:
            seed_doc_titles.append(t)

    q_lower = (query or "").lower()
    q_tokens = set(tokenize(query or ""))

    # 1. 建立实体索引与页面索引
    entity_by_id: Dict[str, Dict] = {}
    chunk_to_entities: Dict[str, List[str]] = {}
    doc_to_entities: Dict[str, List[str]] = {}
    for ent in wiki_entities or []:
        eid = str(ent.get("id") or "")
        if not eid:
            continue
        entity_by_id[eid] = ent
        for cid in ent.get("source_chunk_ids") or []:
            cid_s = str(cid)
            chunk_to_entities.setdefault(cid_s, []).append(eid)
            ch = chunk_by_id.get(cid_s)
            if ch:
                did = _doc_id_of(ch)
                if did:
                    doc_to_entities.setdefault(did, []).append(eid)

    page_by_id: Dict[str, Dict] = {}
    chunk_to_pages: Dict[str, List[str]] = {}
    for page in wiki_pages or []:
        pid = str(page.get("id") or "")
        if not pid:
            continue
        page_by_id[pid] = page
        for cid in page.get("source_chunk_ids") or []:
            chunk_to_pages.setdefault(str(cid), []).append(pid)

    page_neighbors: Dict[str, Set[str]] = {}
    for lk in wiki_links or []:
        src = str(lk.get("from_page_id") or "")
        dst = str(lk.get("to_page_id") or "")
        if src and dst and src != dst:
            page_neighbors.setdefault(src, set()).add(dst)
            page_neighbors.setdefault(dst, set()).add(src)

    # 2. 找到触发桥接的实体（来自 Hop 1 命中片段，或问题里直接提到的实体名/别名）
    seed_entity_ids: Set[str] = set()
    query_entity_ids: Set[str] = set()
    for cid in seed_ids:
        seed_entity_ids.update(chunk_to_entities.get(cid, []))
    for did in seed_doc_ids:
        seed_entity_ids.update(doc_to_entities.get(did, []))

    for eid, ent in entity_by_id.items():
        names = [ent.get("name") or ""] + list(ent.get("aliases") or [])
        for name in names:
            n = str(name).strip().lower()
            if len(n) >= 2 and n in q_lower:
                query_entity_ids.add(eid)
                seed_entity_ids.add(eid)
                break

    # 同时找 Hop 1 命中的 Wiki 页面及其 1 跳邻居页面
    seed_page_ids: Set[str] = set()
    for cid in seed_ids:
        seed_page_ids.update(chunk_to_pages.get(cid, []))
    for pid, page in page_by_id.items():
        title = str(page.get("title") or "").strip().lower()
        if len(title) >= 2 and title in q_lower:
            seed_page_ids.add(pid)

    # 3. 候选跨文档片段打分：cand_id -> (score, via_label, bridge_info)
    candidates: Dict[str, Tuple[float, str, Dict]] = {}

    def consider(cid: str, weight: float, via: str, bridge: Dict):
        if cid in seed_ids or cid not in chunk_by_id:
            return
        ch = chunk_by_id[cid]
        # 优先跨文档展开：如果该片段在全新文档里，给予跨文档加权（同文档相邻片段已有 _with_neighbors 处理）
        did = _doc_id_of(ch)
        cross_doc = bool(did and did not in seed_doc_ids)
        if not cross_doc and len(seed_doc_ids) > 0:
            # 只有同文档片段且已在种子文档里时略降权，优先把跨文档证据顶上来
            weight *= 0.45
        else:
            weight += 0.35
        overlap = _query_overlap(q_tokens, ch.text)
        score = weight + overlap * 1.4
        prev = candidates.get(cid)
        if prev is None or score > prev[0]:
            candidates[cid] = (score, via, bridge)

    # 路径 A：通过共享实体跳到关联原文片段（最强跨文档桥梁）
    for eid in seed_entity_ids:
        ent = entity_by_id.get(eid)
        if not ent:
            continue
        ename = str(ent.get("name") or "").strip()
        ekind = str(ent.get("kind") or "概念")
        base_w = 0.95 if eid in query_entity_ids else 0.55
        bridge = {"kind": "entity", "id": eid, "name": ename, "entity_type": ekind}
        for cid in ent.get("source_chunk_ids") or []:
            consider(str(cid), base_w, "实体「%s」" % ename, bridge)

    # 路径 B：通过 Wiki 页面及页面间链接（[[内链]] / 共用来源）跳到邻居页面的原文片段
    for pid in seed_page_ids:
        page = page_by_id.get(pid)
        if not page:
            continue
        ptitle = str(page.get("title") or "").strip()
        bridge = {"kind": "wiki", "id": pid, "name": ptitle,
                  "entity_type": str(page.get("kind") or "概念")}
        for cid in page.get("source_chunk_ids") or []:
            consider(str(cid), 0.50, "Wiki「%s」" % ptitle, bridge)
        for nb_pid in page_neighbors.get(pid, ()):
            nb = page_by_id.get(nb_pid)
            if not nb:
                continue
            nb_title = str(nb.get("title") or "").strip()
            nb_bridge = {"kind": "wiki", "id": nb_pid, "name": nb_title,
                         "entity_type": str(nb.get("kind") or "概念")}
            for cid in nb.get("source_chunk_ids") or []:
                consider(str(cid), 0.62, "关联页「%s → %s」" % (ptitle, nb_title), nb_bridge)

    if not candidates:
        return GraphExpansion(hits=seeds, extra_hits=[], evidence_path={})

    # 4. 精选 top max_extra 个跨文档补充片段（按总字数和多样性控制）
    ranked = sorted(candidates.items(), key=lambda kv: kv[1][0], reverse=True)
    extra_hits: List[SearchHit] = []
    expanded_chunks: List[Dict] = []
    expanded_docs: List[str] = []
    bridges_seen: Set[str] = set()
    bridges: List[Dict] = []
    used_chars = 0
    base_score = max((float(h.score) for h in seeds), default=0.5)

    for cid, (gscore, via, bridge) in ranked:
        if len(extra_hits) >= max_extra:
            break
        # 必须具备一定桥接质量（跨文档或与查询有词面重合）
        if gscore < 0.70:
            continue
        ch = chunk_by_id[cid]
        if used_chars + len(ch.text) > max_extra_chars and extra_hits:
            continue
        used_chars += len(ch.text)
        # 柔和折算分数，既保留在候选前列，又不压过 Hop 1 最强直接命中
        norm_score = round(min(base_score * 0.92, max(0.05, gscore * 0.45)), 4)
        extra_hits.append(SearchHit(chunk=ch, score=norm_score, bm25=0.0, vector=0.0))
        dtitle = _doc_title_of(ch)
        if dtitle and dtitle not in expanded_docs and dtitle not in seed_doc_titles:
            expanded_docs.append(dtitle)
        bkey = "%s:%s" % (bridge.get("kind"), bridge.get("id"))
        if bkey not in bridges_seen:
            bridges_seen.add(bkey)
            bridges.append(bridge)
        snippet = " ".join((ch.text or "").split())
        expanded_chunks.append({
            "chunk_id": ch.id,
            "title": dtitle,
            "via": via,
            "graph_score": round(gscore, 3),
            "snippet": snippet[:120] + ("…" if len(snippet) > 120 else ""),
            "source_ref": ch.source_ref or {},
        })

    if not extra_hits:
        return GraphExpansion(hits=seeds, extra_hits=[], evidence_path={})

    evidence_path = {
        "used": True,
        "hops": 2,
        "seed_docs": seed_doc_titles[:6],
        "bridges": bridges[:8],
        "expanded_docs": expanded_docs[:6],
        "expanded_chunks": expanded_chunks,
    }
    return GraphExpansion(
        hits=seeds + extra_hits,
        extra_hits=extra_hits,
        evidence_path=evidence_path,
    )
