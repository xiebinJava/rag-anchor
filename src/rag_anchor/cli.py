"""Command-line entrypoints for local ingest and index/publish."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from rag_anchor.config import get_settings
from rag_anchor.db.bootstrap import ensure_default_knowledge_base
from rag_anchor.db.session import create_engine, create_session_factory, session_scope
from rag_anchor.documents.ingestion import DefaultIngestionService
from rag_anchor.embeddings.indexing import DefaultIndexingService
from rag_anchor.embeddings.provider import build_embedding_provider
from rag_anchor.sources.local_files import LocalFileSource
from rag_anchor.uploads.imports import DocumentImportService
from rag_anchor.uploads.service import PreviewService


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rag-anchor")
    sub = parser.add_subparsers(dest="command", required=True)

    ingest = sub.add_parser(
        "ingest",
        help="Parse, chunk, and stage ready revisions (no publish)",
    )
    ingest.add_argument(
        "--path",
        required=True,
        type=Path,
        help="Directory of Markdown/TXT files to ingest",
    )
    ingest.add_argument(
        "--knowledge-base",
        default=None,
        help="Knowledge base id (defaults to RAG_ANCHOR_DEFAULT_KNOWLEDGE_BASE_ID)",
    )
    ingest.add_argument(
        "--stage-only",
        action="store_true",
        default=False,
        help="Stage ready revisions without publishing (Task 3 behavior)",
    )

    index = sub.add_parser(
        "index",
        help=(
            "Build Fake/configured embeddings for the KB snapshot and publish "
            "only after integrity checks"
        ),
    )
    index.add_argument(
        "--knowledge-base",
        default=None,
        help="Knowledge base id (defaults to RAG_ANCHOR_DEFAULT_KNOWLEDGE_BASE_ID)",
    )

    cleanup = sub.add_parser(
        "cleanup-previews",
        help="Delete expired document upload previews",
    )
    del cleanup  # parser registered; no extra args
    return parser


def cmd_ingest(args: argparse.Namespace) -> int:
    settings = get_settings()
    knowledge_base_id = args.knowledge_base or settings.default_knowledge_base_id
    if not args.stage_only:
        print(
            "warning: ingest stages ready revisions only; "
            "use `index` to embed and publish",
            file=sys.stderr,
        )

    source = LocalFileSource(root=args.path)
    documents = source.load_documents()
    if not documents:
        print(f"no supported documents found under {args.path}", file=sys.stderr)
        return 1

    engine = create_engine(settings)
    factory = create_session_factory(engine=engine, settings=settings)
    results: list[dict[str, object]] = []
    with session_scope(factory) as session:
        ensure_default_knowledge_base(session, settings)
        service = DefaultIngestionService.create(
            session, chunk_config=settings.chunk_config()
        )
        for document in documents:
            result = service.ingest(document, knowledge_base_id)
            results.append(
                {
                    "external_id": document.external_id,
                    "document_id": result.document_id,
                    "revision_id": result.revision_id,
                    "chunk_count": result.chunk_count,
                    "status": result.status,
                }
            )

    print(
        json.dumps(
            {"knowledge_base_id": knowledge_base_id, "results": results}, indent=2
        )
    )
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    settings = get_settings()
    knowledge_base_id = args.knowledge_base or settings.default_knowledge_base_id
    engine = create_engine(settings)
    factory = create_session_factory(engine=engine, settings=settings)
    with session_scope(factory) as session:
        ensure_default_knowledge_base(session, settings)
        provider = build_embedding_provider(settings)
        service = DefaultIndexingService.create(
            session,
            settings=settings,
            provider=provider,
            batch_size=settings.embedding_batch_size,
        )
        result = service.build_index(knowledge_base_id)
    print(
        json.dumps(
            {
                "index_version_id": result.index_version_id,
                "knowledge_base_id": result.knowledge_base_id,
                "embedding_version": result.embedding_version,
                "document_count": result.document_count,
                "chunk_count": result.chunk_count,
                "embedding_count": result.embedding_count,
                "published": result.published,
            },
            indent=2,
        )
    )
    return 0 if result.published else 1


def cmd_cleanup_previews(args: argparse.Namespace) -> int:
    del args
    from datetime import UTC, datetime

    settings = get_settings()
    engine = create_engine(settings)
    factory = create_session_factory(engine=engine, settings=settings)
    with session_scope(factory) as session:
        now = datetime.now(UTC)
        deleted = PreviewService(session, settings=settings).delete_expired(now=now)
        deleted += DocumentImportService(session, settings).delete_expired(now=now)
    print(deleted)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "ingest":
        return cmd_ingest(args)
    if args.command == "index":
        return cmd_index(args)
    if args.command == "cleanup-previews":
        return cmd_cleanup_previews(args)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
