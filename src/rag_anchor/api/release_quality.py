"""Authenticated proof of the corpus and model configuration for a release run."""

from pydantic import BaseModel

from rag_anchor.api.exceptions import DocumentImportError
from rag_anchor.evaluation.datasets import EvaluationAccess
from rag_anchor.evaluation.snapshot import PublishedCorpus, published_corpus
from rag_anchor.fingerprints import canonical_digest
from rag_anchor.jobs.evaluation import evaluation_config_key
from rag_anchor.rag.models import QueryResult

PROOF_HEADER = "X-RAG-Anchor-Release-Proof"
INDEX_HEADER = "X-RAG-Anchor-Release-Index"
CORPUS_HEADER = "X-RAG-Anchor-Release-Corpus"
MODEL_HEADER = "X-RAG-Anchor-Release-Model"
ANSWER_IDENTITY_HEADER = "X-RAG-Anchor-Release-Answer-Identity"


class ReleaseCorpusData(BaseModel):
    index_id: str
    corpus_digest: str
    model_config_digest: str


def capture(access: EvaluationAccess, kb_id: str) -> PublishedCorpus:
    with access.session_factory() as session:
        return published_corpus(session, access, kb_id)


def describe(access: EvaluationAccess, corpus: PublishedCorpus) -> ReleaseCorpusData:
    return ReleaseCorpusData(
        index_id=corpus.index_id,
        corpus_digest=canonical_digest(corpus.model_dump(mode="json")),
        model_config_digest=evaluation_config_key(access.settings),
    )


def verify_result(
    before: ReleaseCorpusData,
    after: ReleaseCorpusData,
    corpus: PublishedCorpus,
    result: QueryResult,
) -> None:
    if before != after or result.index_version_id != after.index_id:
        raise DocumentImportError("release_snapshot_changed", 409)
    published = {
        chunk: (document.document_id, document.revision_id)
        for document in corpus.documents
        for chunk in document.chunk_ids
    }
    for hit in result.cited_chunks:
        chunk = hit.chunk
        if published.get(chunk.chunk_id) != (chunk.document_id, chunk.revision_id):
            raise DocumentImportError("release_citation_outside_snapshot", 409)
