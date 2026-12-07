# -*- coding: utf-8 -*-
"""预置知识库（默认知识库 + 公司知识库）：示例资料能灌入，重复启动不重复加。"""
import tempfile
import unittest
from pathlib import Path

from kb.defaults import (COMPANY_DIR, DEFAULT_DIR, ensure_company_library,
                         ensure_default_library, load_company_docs,
                         load_default_docs)
from kb.health import detect_conflicts
from kb.library import Library


class DefaultDocsTest(unittest.TestCase):
    def test_bundled_docs_are_readable(self):
        docs = load_default_docs(DEFAULT_DIR)
        self.assertGreaterEqual(len(docs), 12)
        self.assertTrue(all(len(d["text"]) >= 20 for d in docs))
        self.assertTrue(all(d["title"] for d in docs))
        self.assertTrue(all(d["folder"] for d in docs))

    def test_company_docs_cover_core_domains(self):
        docs = load_company_docs(COMPANY_DIR)
        self.assertGreaterEqual(len(docs), 18)
        self.assertTrue(all(len(d["text"]) >= 100 for d in docs))
        self.assertTrue(all(d["title"] for d in docs))
        folders = {d["folder"] for d in docs}
        for expected in ("制度/人事", "制度/财务", "制度/行政与IT",
                         "研发/架构与规范", "研发/运维与安全", "产品与客户"):
            self.assertIn(expected, folders)

    def test_default_library_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp)
            (docs / "01-示例.md").write_text(
                "# 示例资料\n\n这是一篇用于测试的示例资料，内容足够长。",
                encoding="utf-8")
            lib = Library(mode="bm25")
            first = ensure_default_library(lib, docs)
            self.assertIsNotNone(first)
            self.assertEqual(first["name"], "默认知识库")
            self.assertEqual(len(lib.list_documents(first["id"])), 1)
            again = ensure_default_library(lib, docs)
            self.assertEqual(again["id"], first["id"])
            self.assertEqual(len(lib.list_documents(first["id"])), 1)

    def test_company_library_is_idempotent_and_shared(self):
        lib = Library(mode="bm25")
        first = ensure_company_library(lib, COMPANY_DIR)
        self.assertIsNotNone(first)
        self.assertEqual(first["name"], "公司知识库")
        self.assertEqual(first["visibility"], "shared")
        n_docs = len(lib.list_documents(first["id"]))
        self.assertGreaterEqual(n_docs, 18)
        # 重复灌入幂等，不产生重复文档
        again = ensure_company_library(lib, COMPANY_DIR)
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(len(lib.list_documents(first["id"])), n_docs)
        # 预置的新旧差旅标准对照能被冲突侦测检出
        docs_rows = lib.list_documents(first["id"])
        chunks = lib.collection_chunks(first["id"])
        conflicts = detect_conflicts(docs_rows, chunks)
        self.assertGreaterEqual(len(conflicts), 1)


if __name__ == "__main__":
    unittest.main()
