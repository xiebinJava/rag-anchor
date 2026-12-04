"""Job kind/status constants shared by API and executor."""

from __future__ import annotations

from typing import Literal

JobKind = Literal[
    "reindex_knowledge_base",
    "reindex_document",
    "publish_document_index",
    "sync_knowledge_base",
    "parse_document_import",
    "recheck_cloud_documents",
    "sync_cloud_documents",
    "evaluate_dataset",
    "score_evaluation",
]
JobStatus = Literal["pending", "running", "succeeded", "failed", "cancelled"]

KIND_REINDEX_KB = "reindex_knowledge_base"
KIND_REINDEX_DOCUMENT = "reindex_document"
KIND_PUBLISH_DOCUMENT_INDEX = "publish_document_index"
KIND_SYNC_KB = "sync_knowledge_base"
KIND_PARSE_DOCUMENT_IMPORT = "parse_document_import"
KIND_RECHECK_CLOUD_DOCS = "recheck_cloud_documents"
KIND_SYNC_CLOUD_DOCS = "sync_cloud_documents"
KIND_EVALUATE_DATASET = "evaluate_dataset"
KIND_SCORE_EVALUATION = "score_evaluation"
EVALUATION_JOB_KINDS = (KIND_EVALUATE_DATASET, KIND_SCORE_EVALUATION)

JOB_KINDS: frozenset[str] = frozenset(
    {
        KIND_REINDEX_KB,
        KIND_REINDEX_DOCUMENT,
        KIND_PUBLISH_DOCUMENT_INDEX,
        KIND_SYNC_KB,
        KIND_PARSE_DOCUMENT_IMPORT,
        KIND_RECHECK_CLOUD_DOCS,
        KIND_SYNC_CLOUD_DOCS,
        *EVALUATION_JOB_KINDS,
    }
)
JOB_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "succeeded", "failed", "cancelled"}
)
