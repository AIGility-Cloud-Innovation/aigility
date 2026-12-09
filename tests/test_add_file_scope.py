"""add_file 的查重范围。不连接向量库。"""

from __future__ import annotations

from types import SimpleNamespace

from aigility.rag.service import RAGService, UsageStats


def _service(scroll_points):
    captured = {}

    class Client:
        def scroll(self, **kwargs):
            captured["filter"] = kwargs["scroll_filter"]
            return scroll_points, None

    class Store:
        client = Client()
        collection_name = "timem_knowledge"

        def add_documents(self, chunks):
            captured["chunks"] = chunks

        def get(self, **kwargs):
            captured["get"] = kwargs
            return {"ids": ["other-tenant"], "metadatas": [{"is_deleted": False}]}

    class Ingest:
        def process_documents(self, file_path):
            return [SimpleNamespace(page_content="刑法总论", metadata={})]

    class Embed:
        last_usage = None

        def embed_documents(self, texts):
            return [[0.1] for _ in texts]

        def reset_usage(self):
            return None

        def use_precomputed(self, texts, vectors):
            from contextlib import contextmanager

            @contextmanager
            def _cm():
                yield

            return _cm()

    service = RAGService.__new__(RAGService)
    service.config = SimpleNamespace(
        vector_store=SimpleNamespace(provider="qdrant", collection_name="timem_knowledge"),
        ingestion=SimpleNamespace(enable_small2big=False),
    )
    service.vector_store = Store()
    service.ingestion = Ingest()
    service._embedding_wrapper = Embed()
    service._total_usage = UsageStats()
    service._usage_callbacks = []
    service.doc_meta_info = {}
    service.global_doc_keywords = []
    service._invalidate_bm25 = lambda *args, **kwargs: None
    return service, captured


def _keys(scroll_filter):
    return [condition.key for condition in scroll_filter.must]


def test_new_file_keeps_scope_identity_over_caller_metadata(tmp_path):
    service, captured = _service([])
    path = tmp_path / "law.txt"
    path.write_text("刑法总论", encoding="utf-8")

    service.add_file(
        str(path),
        auto_build_bm25=False,
        metadata={"user_id": "other", "tag": "course"},
        scope_filter={"metadata.user_id": "teacher-li", "metadata.kb_id": "kb-li"},
    )

    assert "metadata.user_id" in _keys(captured["filter"])
    assert "metadata.kb_id" in _keys(captured["filter"])
    chunk = captured["chunks"][0]
    assert chunk.metadata["user_id"] == "teacher-li"
    assert chunk.metadata["kb_id"] == "kb-li"
    assert chunk.metadata["tag"] == "course"
    assert chunk.metadata["file_hash"]
    assert "get" not in captured


def test_deleted_file_restore_stays_inside_scope(tmp_path):
    point = SimpleNamespace(
        id="p1",
        payload={"metadata": {"is_deleted": True}},
    )
    service, captured = _service([point])
    calls = {}

    def restore_document(**kwargs):
        calls["restore"] = kwargs
        return True

    def update_chunks(**kwargs):
        calls["update"] = kwargs
        return True

    service.restore_document = restore_document
    service._update_chunks_metadata = update_chunks
    path = tmp_path / "law.txt"
    path.write_bytes(b"same-bytes")

    service.add_file(
        str(path),
        auto_build_bm25=False,
        scope_filter={"metadata.user_id": "teacher-li", "metadata.kb_id": "kb-li"},
    )

    assert calls["restore"]["filter"] == {
        "metadata.user_id": "teacher-li",
        "metadata.kb_id": "kb-li",
    }
    assert set(calls["update"]) == {"filter_dict", "updates", "tenant_filter"}
    assert calls["update"]["filter_dict"]["file_hash"] == calls["restore"]["file_hash"]
    assert calls["update"]["tenant_filter"]["metadata.kb_id"] == "kb-li"
    assert "chunks" not in captured
