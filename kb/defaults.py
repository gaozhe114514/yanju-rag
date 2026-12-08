# -*- coding: utf-8 -*-
"""预置知识库：启动时从 data/curated/ 灌入「默认知识库」与「公司知识库」。

资料是普通知识库文档，走和用户上传完全相同的解析、切分、引用校验链路；
已有同名文档不会重复添加，用户改过或删掉的内容也不会被启动时覆盖。
"""
from pathlib import Path
from typing import Dict, List, Optional

from .library import Library, LibraryError

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_NAME = "默认知识库"
DEFAULT_DESC = "内置示例资料；无需登录即可试用，只读，可替换为公司真实资料"
DEFAULT_DIR = ROOT / "data" / "curated" / "default"

COMPANY_NAME = "公司知识库"
COMPANY_DESC = "企业共享知识库：涵盖人事考勤、财务报销、行政与 IT、研发规范、故障应急、信息安全与客户支持；登录后全员可读，管理员可维护"
COMPANY_DIR = ROOT / "data" / "curated" / "company"

# 默认知识库示例资料按用途分组，Wiki 树也能看出层级。
DEFAULT_FOLDERS = {
    "00": "开始",
    "01": "产品与使用",
    "02": "产品与使用",
    "03": "产品与使用",
    "04": "协作与会议",
    "05": "常见问题",
    "06": "制度/财务",
    "07": "制度/人事",
    "08": "制度/人事",
    "09": "研发与运维",
    "10": "安全与合规",
    "11": "产品与服务",
}

# 公司知识库按业务域组织多级目录。
COMPANY_FOLDERS = {
    "01": "制度/人事",
    "02": "制度/人事",
    "03": "制度/人事",
    "04": "制度/人事",
    "05": "制度/人事",
    "06": "制度/财务",
    "07": "制度/财务",
    "08": "制度/财务",
    "09": "制度/财务",
    "10": "制度/行政与IT",
    "11": "制度/行政与IT",
    "12": "研发/架构与规范",
    "13": "研发/架构与规范",
    "14": "研发/架构与规范",
    "15": "研发/运维与安全",
    "16": "研发/运维与安全",
    "17": "产品与客户",
    "18": "产品与客户",
    "19": "研发/运维与安全",
    "20": "研发/运维与安全",
    "21": "研发/运维与安全",
    "22": "研发/运维与安全",
}


def default_folder_for(name: str) -> str:
    return DEFAULT_FOLDERS.get(Path(name or "").name[:2], "示例资料")


def company_folder_for(name: str) -> str:
    return COMPANY_FOLDERS.get(Path(name or "").name[:2], "综合资料")


def _load_curated_docs(docs_dir: Path, source_prefix: str,
                       folder_fn) -> List[Dict[str, str]]:
    """读取预置资料：markdown 第一行标题作为文档标题。"""
    folder = Path(docs_dir)
    if not folder.exists():
        return []
    out = []
    for path in sorted(folder.glob("*.md")):
        text = path.read_text(encoding="utf-8").strip()
        if len(text) < 20:
            continue
        title = ""
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#"):
                title = line.lstrip("#").strip()
                break
        out.append({
            "title": title or path.stem,
            "text": text,
            "source": "%s/%s" % (source_prefix, path.name),
            "folder": folder_fn(path.name),
        })
    return out


def load_default_docs(docs_dir: Optional[Path] = None) -> List[Dict[str, str]]:
    """读取默认知识库资料。"""
    return _load_curated_docs(
        Path(docs_dir or DEFAULT_DIR), "data/curated/default", default_folder_for)


def load_company_docs(docs_dir: Optional[Path] = None) -> List[Dict[str, str]]:
    """读取公司知识库资料。"""
    return _load_curated_docs(
        Path(docs_dir or COMPANY_DIR), "data/curated/company", company_folder_for)


def _ensure_curated_library(lib: Library, name: str, desc: str,
                            docs: List[Dict[str, str]],
                            folders_map: Dict[str, str],
                            folder_fn) -> Optional[Dict]:
    """确保指定名称的共享知识库存在并幂等补齐预置资料。"""
    rows = lib.list_collections()
    coll = next((c for c in rows
                 if c.get("name") == name
                 and (c.get("visibility") or "shared") == "shared"), None)
    if coll is None:
        try:
            lib.create_collection(name, desc,
                                  owner_id="", visibility="shared",
                                  created_by="")
        except LibraryError:
            pass  # 多进程同时启动时可能已被另一个进程创建
        rows = lib.list_collections()
        coll = next((c for c in rows
                     if c.get("name") == name
                     and (c.get("visibility") or "shared") == "shared"), None)
    if coll is None:
        return None

    cid = coll["id"]
    existing = {d.get("title") for d in lib.list_documents(cid)}
    for doc in docs:
        if doc["title"] in existing:
            continue
        try:
            lib.add_document(cid, doc["text"], title=doc["title"],
                             source=doc["source"],
                             folder=doc.get("folder") or "",
                             nbytes=len(doc["text"].encode("utf-8")))
            existing.add(doc["title"])
        except LibraryError:
            # 标题不同但正文相同，或单篇超限：跳过，不挡住 API 启动
            continue
    # 老库里的预置资料没有文件夹：按来源文件名补一次，重复执行无副作用。
    for row in lib.list_documents(cid):
        if row.get("folder"):
            continue
        path = Path(row.get("source") or "").name
        if path[:2] in folders_map:
            try:
                lib.move_document(cid, row["id"], folder_fn(path))
            except LibraryError:
                pass
    return lib.get_collection(cid)


def ensure_default_library(lib: Library, docs_dir: Optional[Path] = None) -> Optional[Dict]:
    """确保「默认知识库」存在并补齐示例资料；返回集合详情。"""
    return _ensure_curated_library(
        lib, DEFAULT_NAME, DEFAULT_DESC,
        load_default_docs(docs_dir), DEFAULT_FOLDERS, default_folder_for)


def ensure_company_library(lib: Library, docs_dir: Optional[Path] = None) -> Optional[Dict]:
    """确保「公司知识库」存在并补齐企业共享资料；返回集合详情。"""
    return _ensure_curated_library(
        lib, COMPANY_NAME, COMPANY_DESC,
        load_company_docs(docs_dir), COMPANY_FOLDERS, company_folder_for)
