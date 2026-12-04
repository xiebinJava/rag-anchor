"""Query orchestration behind the HTTP interface."""

from __future__ import annotations

import time

from rag_anchor.config import get_settings
from rag_anchor.generation.citations import DefaultCitationValidator
from rag_anchor.generation.fake import FakeAnswerGenerator
from rag_anchor.generation.grounding import assert_publishable, ground_answer
from rag_anchor.generation.models import ValidatedAnswer
from rag_anchor.generation.provider import AnswerGenerator
from rag_anchor.rag.keyword_retrieval import KeywordRetriever
from rag_anchor.rag.models import QueryResult
from rag_anchor.rag.retrieval import chunk_documents
from rag_anchor.rag.retrieval_models import RetrievalRequest, Retriever
from rag_anchor.rag.source import KnowledgeSource


class QueryService:
    """Coordinate a source, retriever, generator, and citation validator."""

    def __init__(
        self,
        source: KnowledgeSource,
        retriever: Retriever | None = None,
        answer_generator: AnswerGenerator | None = None,
        citation_validator: DefaultCitationValidator | None = None,
        *,
        default_knowledge_base_id: str | None = None,
        embedding_version: str | None = None,
        embedding_provider: str | None = None,
        embedding_model_key: str | None = None,
        answer_provider: str | None = None,
    ) -> None:
        settings = get_settings()
        self._default_knowledge_base_id = (
            default_knowledge_base_id or settings.default_knowledge_base_id
        )
        self._embedding_version = embedding_version or settings.embedding_version
        self._embedding_provider = embedding_provider or settings.embedding_provider
        self._embedding_model_key = embedding_model_key or settings.embedding_model_key
        self._answer_provider = answer_provider or settings.answer_provider
        if retriever is None:
            chunks = chunk_documents(source.load_documents())
            self._retriever: Retriever = KeywordRetriever(chunks)
        else:
            self._retriever = retriever
        self._answer_generator = answer_generator or FakeAnswerGenerator()
        self._citation_validator = citation_validator or DefaultCitationValidator()

    @property
    def default_knowledge_base_id(self) -> str:
        return self._default_knowledge_base_id

    @property
    def retriever(self) -> Retriever:
        return self._retriever

    def query(
        self,
        question: str,
        top_k: int,
        *,
        knowledge_base_id: str | None = None,
    ) -> QueryResult:
        kb_id = knowledge_base_id or self._default_knowledge_base_id
        result = self._retriever.retrieve(
            RetrievalRequest(
                question=question,
                knowledge_base_id=kb_id,
                top_k=top_k,
            )
        )
        embedding_version = self._embedding_version
        last_embedding = getattr(self._retriever, "last_embedding_version", None)
        if isinstance(last_embedding, str):
            embedding_version = last_embedding
        evidence = result.items
        if not evidence or result.no_match:
            return QueryResult(
                answer=None,
                evidence=(),
                no_answer=True,
                cited_chunks=(),
                retriever_version=result.retriever_version,
                embedding_version=embedding_version,
                embedding_provider=self._embedding_provider,
                embedding_model_key=self._embedding_model_key,
                answer_provider=self._answer_provider,
            )

        gen_started = time.perf_counter()
        validated: ValidatedAnswer = assert_publishable(
            ground_answer(
                self._answer_generator,
                question,
                evidence,
                validator=self._citation_validator,
            )
        )
        generation_latency_ms = round((time.perf_counter() - gen_started) * 1000.0, 3)
        generator_model_key = getattr(self._answer_generator, "model_key", None)
        if not isinstance(generator_model_key, str):
            generator_model_key = None
        return QueryResult(
            answer=validated.answer,
            evidence=evidence,
            no_answer=validated.no_answer,
            cited_chunks=validated.cited_chunks,
            retriever_version=result.retriever_version,
            embedding_version=embedding_version,
            generator_version=validated.generator_version,
            generator_model_key=generator_model_key,
            generation_latency_ms=generation_latency_ms,
            embedding_provider=self._embedding_provider,
            embedding_model_key=self._embedding_model_key,
            answer_provider=self._answer_provider,
        )
