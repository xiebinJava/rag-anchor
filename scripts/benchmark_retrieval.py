"""Measure scoped and whole-library retrieval against disposable synthetic data."""

from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from time import perf_counter

from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from rag_anchor.config import Settings
from rag_anchor.db.models import (
    Chunk,
    ChunkEmbedding,
    Document,
    DocumentRevision,
    IndexVersion,
    KnowledgeBase,
)
from rag_anchor.db.session import create_engine, create_session_factory
from rag_anchor.embeddings.fake import FakeEmbeddingProvider
from rag_anchor.rag.db_retrieval import PgHybridRetriever
from rag_anchor.rag.retrieval_models import RetrievalRequest

QUESTIONS = ("RUNBOOK_REOPEN_LIMIT", "RUNBOOK_RENEW_LIMIT", "RUNBOOK_REPORT_LIMIT")
DIMENSIONS = 3072
CHUNKS_PER_DOCUMENT = 10


def seed(
    session: Session, settings: Settings, provider: FakeEmbeddingProvider, count: int
) -> tuple[str, str, tuple[str, ...], int]:
    library = f"capacity-{count}"
    index_id = f"{library}-index"
    docs = tuple(f"{library}-document-{i}" for i in range(count // CHUNKS_PER_DOCUMENT))
    revisions = tuple(f"{doc}-rev" for doc in docs)
    config = settings.chunk_config().stable_hash()
    session.add(KnowledgeBase(id=library, name=library))
    session.flush()
    session.execute(
        insert(Document),
        [
            dict(
                id=doc,
                knowledge_base_id=library,
                source_type="fixture",
                external_id=doc,
                title="Synthetic operational notes",
                source_url="",
            )
            for doc in docs
        ],
    )
    session.execute(
        insert(DocumentRevision),
        [
            dict(
                id=rev,
                document_id=doc,
                content_hash=rev,
                status="active",
                chunk_config_hash=config,
            )
            for rev, doc in zip(revisions, docs, strict=True)
        ],
    )
    session.execute(
        update(Document),
        [
            {"id": doc, "active_revision_id": rev}
            for doc, rev in zip(docs, revisions, strict=True)
        ],
    )
    session.add(
        IndexVersion(
            id=index_id,
            knowledge_base_id=library,
            embedding_version=provider.embedding_version,
            model_key=provider.model_key,
            chunk_config_hash=config,
            status="active",
        )
    )
    session.flush()
    session.execute(
        update(KnowledgeBase)
        .where(KnowledgeBase.id == library)
        .values(active_index_version_id=index_id)
    )
    signals = provider.embed_documents(QUESTIONS)
    noise = provider.embed_documents(
        [f"synthetic background topic {n}" for n in range(32)]
    )
    for start in range(0, count, 256):
        texts: list[dict[str, object]] = []
        vectors: list[dict[str, object]] = []
        for i in range(start, min(start + 256, count)):
            doc_no, position = divmod(i, CHUNKS_PER_DOCUMENT)
            chunk_id = f"{docs[doc_no]}-chunk-{position}"
            direct = position == 0 and doc_no < len(QUESTIONS)
            text = (
                QUESTIONS[doc_no] + " is configured to 42 units."
                if direct
                else (
                    f"Operational background topic {i % 32}. "
                    + "This synthetic section describes routine maintenance. " * 7
                )
            )
            texts.append(
                dict(
                    id=chunk_id,
                    revision_id=revisions[doc_no],
                    position=position,
                    text=text,
                    token_count=len(text.split()),
                )
            )
            vectors.append(
                dict(
                    id=chunk_id,
                    chunk_id=chunk_id,
                    index_version_id=index_id,
                    embedding_version=provider.embedding_version,
                    model_key=provider.model_key,
                    dimensions=provider.dimensions,
                    vector=signals[doc_no] if direct else noise[i % len(noise)],
                )
            )
        session.execute(insert(Chunk), texts)
        session.execute(insert(ChunkEmbedding), vectors)
    size = session.scalar(
        select(func.sum(func.pg_column_size(ChunkEmbedding.vector))).where(
            ChunkEmbedding.index_version_id == index_id
        )
    )
    return library, index_id, docs[: len(QUESTIONS)], int(size or 0)


def measure(
    factory: sessionmaker[Session],
    settings: Settings,
    provider: FakeEmbeddingProvider,
    library: str,
    index_id: str,
    documents: tuple[str, ...],
    scope: tuple[str, ...],
    samples: int,
    concurrency: int,
) -> dict[str, int | float]:
    def retrieve(i: int) -> float:
        ordinal = i % len(QUESTIONS)
        retriever = PgHybridRetriever(factory, settings, provider)
        started = perf_counter()
        result = retriever.retrieve(
            RetrievalRequest(
                question=QUESTIONS[ordinal],
                knowledge_base_id=library,
                top_k=5,
                candidate_k=20,
                document_ids=scope,
            )
        )
        elapsed = (perf_counter() - started) * 1000
        assert result.index_id == index_id
        assert any(
            row.chunk.chunk_id == f"{documents[ordinal]}-chunk-0"
            for row in result.items
        )
        assert not scope or all(row.chunk.document_id in scope for row in result.items)
        return elapsed

    for i in range(len(QUESTIONS)):
        retrieve(i)
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        times = sorted(executor.map(retrieve, range(samples)))
    return {
        "samples": len(times),
        "required_hit": len(times),
        "p50_ms": round(times[ceil(len(times) * 0.5) - 1], 2),
        "p95_ms": round(times[ceil(len(times) * 0.95) - 1], 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=24)
    args = parser.parse_args()
    if not 8 <= args.samples <= 120:
        parser.error("--samples must be between 8 and 120")
    url = make_url(os.environ["RAG_ANCHOR_DATABASE_URL"])
    if url.host not in {"127.0.0.1", "::1"} or not (url.database or "").startswith(
        "rag_anchor_capacity_"
    ):
        parser.error("use a disposable loopback database named rag_anchor_capacity_*")
    settings = Settings(
        database_url=url.render_as_string(hide_password=False),
        embedding_dimensions=DIMENSIONS,
    )
    provider = FakeEmbeddingProvider(dimensions=DIMENSIONS)
    engine = create_engine(settings)
    factory = create_session_factory(engine, settings)
    try:
        with factory() as session:
            if session.scalar(select(func.count()).select_from(Document)):
                parser.error("the benchmark requires an empty migrated database")
        suites: list[dict[str, object]] = []
        for count in (300, 1500, 5000):
            with factory.begin() as session:
                library, index, docs, bytes_used = seed(
                    session, settings, provider, count
                )
            for concurrency in (1, 4):
                for scoped in (False, True):
                    measured = measure(
                        factory,
                        settings,
                        provider,
                        library,
                        index,
                        docs,
                        docs if scoped else (),
                        args.samples,
                        concurrency,
                    )
                    suites.append(
                        dict(
                            chunks=count,
                            documents=count // CHUNKS_PER_DOCUMENT,
                            scope="selected" if scoped else "whole",
                            selected_documents=len(docs) if scoped else None,
                            concurrency=concurrency,
                            vector_bytes=bytes_used,
                            **measured,
                        )
                    )
        print(json.dumps({"dimensions": DIMENSIONS, "suites": suites}, indent=2))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
