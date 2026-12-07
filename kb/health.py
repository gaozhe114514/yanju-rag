# -*- coding: utf-8 -*-
"""知识库健康体检与自愈引擎（Knowledge Health & Self-Healing）。

两大闭环能力：
1. 跨文档冲突侦测（Conflict Detection）：
   基于实体图谱与主题重合，自动比对不同文档对同一实体/条款给出的定量标准
   （金额、天数、上限、比例、大小等）或规则极性（允许/禁止、必须/无需），
   定位「新旧文档打架」，并附带双方逐字原文供管理员核对。
2. 缺口盲区聚类与一键回放自愈（Gap Clustering & Replay）：
   把历史拒答记录按语义词面聚成高频知识盲区；管理员补入新资料后，可一键
   回放验证历史拒答问题是否已被当前知识库覆盖并给出逐字引用。
"""
import hashlib
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

from retrieval.tokenize import tokenize

# 提取带明确量纲的定量数值，避免拿年份（如 2026 年）或编号（如 第 1 条）误报冲突
_METRIC_RE = re.compile(
    r"(?<!\d)(\d+(?:\.\d+)?)\s*"
    r"(元/天|元/晚|元/人|元/月|元|万元|千元|天|个工作日|工作日|小时|分钟|秒|%|％|个月|人|名|次|MB|GB|KB|字|篇|段)"
)

_UNIT_NORM = {
    "％": "%",
    "个工作日": "工作日",
}

# 同类上下文主题锚词：两句同时落在同一类主题上才判数值冲突，显著压低误报
_CONTEXT_STOP = {
    "公司", "我们", "可以", "需要", "应该", "一般", "如果", "以及", "或者",
    "默认", "知识", "资料", "文档", "系统", "内容", "使用", "进行", "通过",
    "一个", "这个", "那个", "所有", "全部", "支持", "提供", "包括", "相关",
}

_POS_RULES = (
    ("免登录", "需要登录"),
    ("无需登录", "需要登录"),
    ("免审批", "必须审批"),
    ("无需审批", "需要审批"),
    ("允许", "禁止"),
    ("允许", "不允许"),
    ("允许", "严禁"),
    ("支持", "不支持"),
    ("必须", "无需"),
    ("必须", "不需要"),
    ("公开", "仅本人"),
    ("免费", "收费"),
)

_SENT_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


def _sentences(text: str) -> List[str]:
    out = []
    for seg in _SENT_SPLIT_RE.split(text or ""):
        s = " ".join(seg.split()).strip()
        if len(s) >= 8:
            out.append(s)
    return out


def _extract_metrics(sentence: str) -> List[Tuple[str, str]]:
    """返回 [(数值字符串, 归一化单位)]。"""
    found = []
    for m in _METRIC_RE.finditer(sentence):
        val = m.group(1)
        unit = _UNIT_NORM.get(m.group(2), m.group(2))
        # 过滤明显的年份（四位数如 2024）
        if len(val) == 4 and val.startswith(("19", "20")):
            continue
        found.append((val, unit))
    return found


def _keywords(text: str) -> Set[str]:
    toks = set()
    for t in tokenize(text):
        if len(t) >= 2 and not t.isdigit() and t not in _CONTEXT_STOP:
            toks.add(t)
    return toks


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / max(1, len(a | b))


def _conflict_id(doc_a: str, doc_b: str, entity: str, metric: str) -> str:
    pair = "|".join(sorted([doc_a, doc_b])) + "|" + entity + "|" + metric
    return "cf-" + hashlib.sha1(pair.encode("utf-8")).hexdigest()[:10]


def detect_conflicts(
    docs: Sequence[Dict],
    chunks: Sequence[Dict],
    entities: Sequence[Dict] = (),
    max_conflicts: int = 20,
) -> List[Dict]:
    """扫描知识库跨文档片段，返回按严重度排序的疑似冲突列表。"""
    doc_titles = {str(d.get("id") or ""): str(d.get("title") or "未命名资料")
                  for d in (docs or [])}
    if len(doc_titles) < 2 or not chunks:
        return []

    # 1. 建立实体名表（用于实体归组与语境锚定）
    ent_names: List[Tuple[str, List[str]]] = []
    chunk_entities: Dict[str, List[str]] = {}
    for e in entities or []:
        name = str(e.get("name") or "").strip()
        if len(name) < 2:
            continue
        aliases = [str(a).strip() for a in (e.get("aliases") or []) if len(str(a).strip()) >= 2]
        ent_names.append((name, [name] + aliases))
        for cid in e.get("source_chunk_ids") or []:
            chunk_entities.setdefault(str(cid), []).append(name)

    # 2. 拆出带特征的候选句
    records = []
    for ch in chunks:
        cid = str(ch.get("id") or "")
        did = str(ch.get("document_id") or "")
        if not did:
            continue
        title = str(ch.get("title") or doc_titles.get(did) or "未命名资料")
        ch_ents = set(chunk_entities.get(cid, []))
        for sent in _sentences(str(ch.get("text") or "")):
            metrics = _extract_metrics(sent)
            matched_ents = set()
            for ename, forms in ent_names:
                if any(f in sent for f in forms):
                    matched_ents.add(ename)
            if not matched_ents and ch_ents:
                # 句子本身没重复写全称时，若只有一个主导实体也允许归入
                if len(ch_ents) == 1:
                    matched_ents.update(ch_ents)
            kws = _keywords(sent)
            records.append({
                "doc_id": did,
                "doc_title": title,
                "chunk_id": cid,
                "sentence": sent,
                "metrics": metrics,
                "entities": matched_ents,
                "kws": kws,
            })

    # 3. 跨文档两两比对（按共享实体或高主题词重合）
    seen_keys: Set[str] = set()
    conflicts: List[Dict] = []

    n = len(records)
    for i in range(n):
        a = records[i]
        for j in range(i + 1, n):
            b = records[j]
            if a["doc_id"] == b["doc_id"]:
                continue

            shared_ents = sorted(a["entities"] & b["entities"])
            kw_sim = _jaccard(a["kws"], b["kws"])
            shared_kws = sorted(a["kws"] & b["kws"])
            # 必须至少共享 1 个实体，或词面主题重合足够高（≥3 个实词且 Jaccard≥0.22）
            if not shared_ents and not (len(shared_kws) >= 3 and kw_sim >= 0.22):
                continue

            anchor = shared_ents[0] if shared_ents else " / ".join(shared_kws[:2])

            # (A) 数值 / 标准冲突：同单位不同值 + 语境相关
            if a["metrics"] and b["metrics"]:
                unit_a: Dict[str, Set[str]] = {}
                for v, u in a["metrics"]:
                    unit_a.setdefault(u, set()).add(v)
                unit_b: Dict[str, Set[str]] = {}
                for v, u in b["metrics"]:
                    unit_b.setdefault(u, set()).add(v)
                for unit in sorted(set(unit_a) & set(unit_b)):
                    vals_a = unit_a[unit]
                    vals_b = unit_b[unit]
                    if vals_a == vals_b or (vals_a & vals_b):
                        continue
                    # 要求上下文确有关联（避免两篇文档都写「3 天」但说的是不同事）
                    if kw_sim < 0.14 and len(shared_kws) < 2:
                        continue
                    va = sorted(vals_a)[0] + unit
                    vb = sorted(vals_b)[0] + unit
                    cid_key = _conflict_id(a["doc_id"], b["doc_id"], anchor, "num:" + unit)
                    if cid_key in seen_keys:
                        continue
                    seen_keys.add(cid_key)
                    conflicts.append({
                        "id": cid_key,
                        "kind": "numeric",
                        "severity": "high",
                        "entity": anchor,
                        "metric": "%s vs %s" % (va, vb),
                        "summary": "两篇文档对「%s」的定量标准不一致（%s vs %s）" % (anchor, va, vb),
                        "left": {
                            "document_id": a["doc_id"],
                            "document_title": a["doc_title"],
                            "chunk_id": a["chunk_id"],
                            "quote": a["sentence"],
                            "value": va,
                        },
                        "right": {
                            "document_id": b["doc_id"],
                            "document_title": b["doc_title"],
                            "chunk_id": b["chunk_id"],
                            "quote": b["sentence"],
                            "value": vb,
                        },
                    })
                    if len(conflicts) >= max_conflicts:
                        return conflicts

            # (B) 规则极性冲突：同一对象出现相反约束词
            if kw_sim >= 0.24 or (shared_ents and kw_sim >= 0.16):
                for pos, neg in _POS_RULES:
                    a_pos, a_neg = (pos in a["sentence"]), (neg in a["sentence"])
                    b_pos, b_neg = (pos in b["sentence"]), (neg in b["sentence"])
                    if (a_pos and not a_neg and b_neg and not b_pos) or (
                        b_pos and not b_neg and a_neg and not a_pos
                    ):
                        val_a = pos if a_pos else neg
                        val_b = neg if a_pos else pos
                        cid_key = _conflict_id(a["doc_id"], b["doc_id"], anchor, "pol:" + pos + ":" + neg)
                        if cid_key in seen_keys:
                            continue
                        seen_keys.add(cid_key)
                        conflicts.append({
                            "id": cid_key,
                            "kind": "policy",
                            "severity": "medium",
                            "entity": anchor,
                            "metric": "%s vs %s" % (val_a, val_b),
                            "summary": "两篇文档对「%s」的规则描述存在相反表述（%s vs %s）" % (
                                anchor, val_a, val_b),
                            "left": {
                                "document_id": a["doc_id"],
                                "document_title": a["doc_title"],
                                "chunk_id": a["chunk_id"],
                                "quote": a["sentence"],
                                "value": val_a,
                            },
                            "right": {
                                "document_id": b["doc_id"],
                                "document_title": b["doc_title"],
                                "chunk_id": b["chunk_id"],
                                "quote": b["sentence"],
                                "value": val_b,
                            },
                        })
                        if len(conflicts) >= max_conflicts:
                            return conflicts
                        break

    # 高严重度（定量冲突）排前
    conflicts.sort(key=lambda x: (0 if x["severity"] == "high" else 1, x["entity"]))
    return conflicts[:max_conflicts]


def cluster_gaps(records: Sequence[Dict], limit: int = 15) -> List[Dict]:
    """把历史拒答记录按词面相似度聚成高频知识盲区清单。"""
    clusters: List[Dict] = []
    for rec in records or []:
        q = " ".join(str(rec.get("query") or "").split()).strip()
        if not q:
            continue
        q_kws = _keywords(q) or set(tokenize(q))
        ts = str(rec.get("ts") or "")
        reason = str(rec.get("reason") or "")

        matched = None
        for cl in clusters:
            if q == cl["representative"] or _jaccard(q_kws, cl["_kws"]) >= 0.45:
                matched = cl
                break
        if matched is None:
            clusters.append({
                "id": "gap-" + hashlib.sha1(q.encode("utf-8")).hexdigest()[:8],
                "representative": q,
                "queries": [q],
                "count": 1,
                "last_ts": ts,
                "reasons": [reason] if reason else [],
                "_kws": set(q_kws),
            })
        else:
            matched["count"] += 1
            if q not in matched["queries"] and len(matched["queries"]) < 5:
                matched["queries"].append(q)
            if ts > matched["last_ts"]:
                matched["last_ts"] = ts
            if reason and reason not in matched["reasons"]:
                matched["reasons"].append(reason)
            matched["_kws"].update(q_kws)

    clusters.sort(key=lambda c: (-c["count"], c["last_ts"]), reverse=False)
    out = []
    for cl in clusters[:limit]:
        out.append({
            "id": cl["id"],
            "query": cl["representative"],
            "similar_queries": cl["queries"],
            "count": cl["count"],
            "last_ts": cl["last_ts"],
            "reason": cl["reasons"][0] if cl["reasons"] else "资料未覆盖",
        })
    return out


def health_score(docs_count: int, failed_docs: int,
                 conflicts_count: int, gap_clusters_count: int) -> int:
    """计算 0–100 的知识库健康分，供健康体检页顶部直观展示。"""
    if docs_count <= 0:
        return 0
    score = 100
    score -= min(30, failed_docs * 10)
    score -= min(40, conflicts_count * 12)
    score -= min(25, gap_clusters_count * 5)
    return max(10, score)


def replay_gap_query(query: str, pipeline) -> Dict:
    """对历史盲区问题在当前知识库重新跑一次可验证问答，检验是否已自愈。"""
    q = (query or "").strip()
    if not q:
        return {"query": "", "healed": False, "reason": "问题不能为空",
                "answer": "", "citations": [], "evidence_path": {}}
    if pipeline is None:
        return {"query": q, "healed": False, "reason": "知识库暂无可用资料",
                "answer": "", "citations": [], "evidence_path": {}}
    res = pipeline.answer(q)
    pool = res.context or res.hits
    by_id = {h.chunk.id: h.chunk for h in pool}
    cites = []
    for c in res.citations or []:
        cid = c.get("chunk_id") or ""
        ch = by_id.get(cid)
        cites.append({
            "chunk_id": cid,
            "quote": c.get("quote") or "",
            "title": ch.title if ch else "",
            "source_ref": ch.source_ref if ch else {},
        })
    return {
        "query": q,
        "healed": (not res.refused) and bool(cites),
        "refused": bool(res.refused),
        "reason": res.reason or "",
        "answer": res.answer or "",
        "citations": cites,
        "evidence_path": dict(getattr(res, "evidence_path", None) or {}),
    }
