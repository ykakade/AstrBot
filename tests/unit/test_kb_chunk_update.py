"""Tests for editing a knowledge base chunk in place.

Failure modes guarded here:
1. A dense or sparse index keeps serving the text from before the edit.
2. A failed edit leaves the stored text and its vector out of step.
3. An edit reaches a chunk through a document that does not own it.
"""

import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.knowledge_base.kb_db_sqlite import KBSQLiteDatabase
from astrbot.core.knowledge_base.kb_helper import KBHelper
from astrbot.core.knowledge_base.models import KBDocument, KnowledgeBase
from astrbot.core.provider.provider import EmbeddingProvider
from astrbot.dashboard.services.knowledge_base_service import (
    KnowledgeBaseService,
    KnowledgeBaseServiceError,
)

CHUNKS = {"chunk-0": "apple", "chunk-1": "banana", "chunk-2": "apple banana"}


class KeywordEmbeddingProvider(EmbeddingProvider):
    """Embed text as keyword flags so nearest-neighbor results are predictable."""

    def __init__(self) -> None:
        super().__init__({}, {})
        self.embedded: list[str] = []

    async def get_embedding(self, text: str) -> list[float]:
        return [float(word in text) for word in ("apple", "banana", "cherry")]

    async def get_embeddings(self, text: list[str]) -> list[list[float]]:
        self.embedded.extend(text)
        return [await self.get_embedding(item) for item in text]

    def get_dim(self) -> int:
        return 3


@pytest_asyncio.fixture(params=["contentless_delete", "legacy_fts"])
async def kb(request, tmp_path):
    kb_db = KBSQLiteDatabase(str(tmp_path / "kb.db"))
    await kb_db.initialize()
    kb = KnowledgeBase(kb_id="kb-1", kb_name="KB", embedding_provider_id="embedding")
    provider = KeywordEmbeddingProvider()
    helper = KBHelper(
        kb_db,
        kb,
        SimpleNamespace(get_provider_by_id=AsyncMock(return_value=provider)),
        str(tmp_path),
        chunker=None,
    )
    if request.param == "legacy_fts":
        # Databases created by SQLite < 3.43 need the old text to unindex a row.
        with sqlite3.connect(helper.kb_dir / "doc.db") as conn:
            conn.execute(
                "CREATE VIRTUAL TABLE documents_fts USING "
                "fts5(search_text, content='', tokenize='unicode61')"
            )
    await helper.initialize()
    async with kb_db.get_db() as session, session.begin():
        for doc_id in ("doc-1", "doc-2"):
            session.add(
                KBDocument(
                    doc_id=doc_id,
                    kb_id="kb-1",
                    doc_name="Fruit Guide.txt",
                    file_type="txt",
                    file_size=1,
                    file_path="",
                    chunk_count=len(CHUNKS),
                )
            )
    await helper.vec_db.insert_batch(
        contents=list(CHUNKS.values()),
        metadatas=[
            {"kb_id": "kb-1", "kb_doc_id": "doc-1", "chunk_index": index}
            for index in range(len(CHUNKS))
        ],
        ids=list(CHUNKS),
    )
    provider.embedded.clear()

    service = KnowledgeBaseService.__new__(KnowledgeBaseService)
    service.core_lifecycle = SimpleNamespace(
        kb_manager=SimpleNamespace(get_kb=AsyncMock(return_value=helper))
    )
    yield SimpleNamespace(helper=helper, service=service, provider=provider)

    await helper.terminate()
    await kb_db.close()


async def _nearest(helper: KBHelper, query: str) -> tuple[str, float]:
    result = (await helper.vec_db.retrieve(query, top_k=1))[0]
    return result.data["doc_id"], result.similarity


async def _sparse_ids(helper: KBHelper, token: str) -> set[str]:
    rows = await helper.vec_db.document_storage.search_sparse([token], limit=10)
    assert rows is not None, "FTS5 must be available for this test"
    return {row["doc_id"] for row in rows}


def _edit(chunk_id: str = "chunk-1", doc_id: str = "doc-1", content="cherry"):
    return {
        "kb_id": "kb-1",
        "chunk_id": chunk_id,
        "doc_id": doc_id,
        "content": content,
    }


@pytest.mark.asyncio
async def test_edit_replaces_text_in_every_index_and_keeps_position(kb):
    await kb.service.update_chunk(_edit(content="  cherry\n"))

    # Uploads embed the document title with each chunk; edits must match.
    assert kb.provider.embedded == ["Fruit Guide\n\ncherry"]
    assert await _sparse_ids(kb.helper, "cherry") == {"chunk-1"}
    assert await _sparse_ids(kb.helper, "banana") == {"chunk-2"}

    # Reload from disk to prove that the vector was persisted, not only cached.
    await kb.helper.terminate()
    await kb.helper.initialize()
    assert await _nearest(kb.helper, "cherry") == ("chunk-1", 1.0)
    assert kb.helper.vec_db.embedding_storage.index.ntotal == len(CHUNKS)
    chunks = await kb.helper.get_chunks_by_doc_id("doc-1")
    assert [(c["chunk_id"], c["chunk_index"], c["content"]) for c in chunks] == [
        ("chunk-0", 0, "apple"),
        ("chunk-1", 1, "cherry"),
        ("chunk-2", 2, "apple banana"),
    ]


@pytest.mark.asyncio
async def test_failed_index_save_keeps_old_text_and_vector(kb, monkeypatch):
    monkeypatch.setattr(
        kb.helper.vec_db.embedding_storage,
        "save_index",
        AsyncMock(side_effect=OSError("disk full")),
    )

    with pytest.raises(OSError, match="disk full"):
        await kb.service.update_chunk(_edit())

    assert await _sparse_ids(kb.helper, "cherry") == set()
    assert await _sparse_ids(kb.helper, "banana") == {"chunk-1", "chunk-2"}
    assert await _nearest(kb.helper, "banana") == ("chunk-1", 1.0)
    assert kb.helper.vec_db.embedding_storage.index.ntotal == len(CHUNKS)


@pytest.mark.asyncio
async def test_unusable_embedding_leaves_chunk_unchanged(kb, monkeypatch):
    monkeypatch.setattr(
        kb.provider, "get_embeddings", AsyncMock(return_value=[[1.0, 0.0]])
    )

    with pytest.raises(ValueError, match="维度"):
        await kb.service.update_chunk(_edit())

    assert await _sparse_ids(kb.helper, "banana") == {"chunk-1", "chunk-2"}
    assert await _nearest(kb.helper, "banana") == ("chunk-1", 1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("data", "message"),
    [
        (_edit(doc_id="doc-2"), "文本块不存在"),
        (_edit(chunk_id="missing"), "文本块不存在"),
        (_edit(content=" \n"), "内容不能为空"),
    ],
)
async def test_rejected_edits_do_not_reach_the_embedding_provider(kb, data, message):
    with pytest.raises(KnowledgeBaseServiceError, match=message):
        await kb.service.update_chunk(data)

    assert kb.provider.embedded == []
    assert await _sparse_ids(kb.helper, "banana") == {"chunk-1", "chunk-2"}


@pytest.mark.asyncio
async def test_chunk_deleted_while_embedding_is_not_recreated(kb, monkeypatch):
    async def delete_then_embed(texts: list[str]) -> list[list[float]]:
        await kb.helper.vec_db.delete("chunk-1")
        return [[0.0, 0.0, 1.0]]

    monkeypatch.setattr(kb.provider, "get_embeddings", delete_then_embed)

    with pytest.raises(KnowledgeBaseServiceError, match="文本块不存在"):
        await kb.service.update_chunk(_edit())

    assert kb.helper.vec_db.embedding_storage.index.ntotal == len(CHUNKS) - 1
    assert await _sparse_ids(kb.helper, "cherry") == set()
