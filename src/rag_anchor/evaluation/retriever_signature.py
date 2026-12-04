"""Version all ranking rules used by the evaluation snapshot."""

from rag_anchor.rag.hybrid_retrieval import HYBRID_RETRIEVER_VERSION
from rag_anchor.rag.keyword_retrieval import KEYWORD_RETRIEVER_VERSION
from rag_anchor.rag.vector_retrieval import VECTOR_RETRIEVER_VERSION

EVALUATION_RETRIEVER_VERSION = (
    f"{HYBRID_RETRIEVER_VERSION}/{VECTOR_RETRIEVER_VERSION}/{KEYWORD_RETRIEVER_VERSION}"
)


# Scoped snapshots require workers that apply the per-case filter.
SCOPED_EVALUATION_RETRIEVER_VERSION = (
    f"{EVALUATION_RETRIEVER_VERSION}+document-scope-v1"
)


def has_retrieval_component_versions(signature: str) -> bool:
    versions = signature.split("/")
    return len(versions) == 3 and all(versions)
