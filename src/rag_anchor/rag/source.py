"""Knowledge-source seams and the local Markdown fixture adapter."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from rag_anchor.documents.models import SourceDocument
from rag_anchor.rag.models import Document


class KnowledgeSource(Protocol):
    """Provide the documents inside the configured knowledge scope.

    Query path (Task 1–5 lexical / HTTP): returns in-memory ``Document``.
    Ingestion uses ``sources.local_files.IngestionSource`` / ``LocalFileSource``
    which returns ``SourceDocument`` — dual-source until Task 5 wires DB retrieval.
    """

    def load_documents(self) -> tuple[Document, ...]: ...


@dataclass(frozen=True, slots=True)
class MarkdownFixtureSource:
    """Load synthetic Markdown documents from one explicit directory."""

    root: Path

    def load_documents(self) -> tuple[Document, ...]:
        if not self.root.is_dir():
            raise FileNotFoundError(f"Fixture root does not exist: {self.root}")

        documents: list[Document] = []
        for path in sorted(self.root.glob("*.md")):
            content = path.read_text(encoding="utf-8").strip()
            title = self._title_for(path, content)
            documents.append(
                Document(
                    document_id=path.stem,
                    title=title,
                    source_url=f"fixture://{path.stem}",
                    content=content,
                )
            )
        return tuple(documents)

    @staticmethod
    def _title_for(path: Path, content: str) -> str:
        for line in content.splitlines():
            if line.startswith("# "):
                return line.removeprefix("# ").strip()
        raise ValueError(f"Markdown fixture has no title: {path}")


def source_document_to_memory_document(source: SourceDocument) -> Document:
    """Bridge SourceDocument → in-memory query Document until Task 5.

    Uses the file stem of ``external_id`` as ``document_id`` to match the
    existing fixture-based evaluation identity where possible.
    """

    stem = Path(source.external_id).stem
    return Document(
        document_id=stem,
        title=source.title,
        source_url=source.source_url,
        content=source.content,
    )


def default_fixture_source() -> MarkdownFixtureSource:
    """Build the source for the repository's synthetic knowledge fixture."""

    repository_root = Path(__file__).resolve().parents[3]
    return MarkdownFixtureSource(repository_root / "fixtures" / "knowledge")
