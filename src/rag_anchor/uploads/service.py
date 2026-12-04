"""PreviewService: create, own, update, consume, and expire upload previews."""

from __future__ import annotations

from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from uuid import uuid4

from sqlalchemy import CursorResult, delete
from sqlalchemy.orm import Session

from rag_anchor.config import Settings, get_settings
from rag_anchor.db.models import DocumentPreview, KnowledgeBase
from rag_anchor.documents.chunk_config import ChunkConfig, chunk_config_from_json
from rag_anchor.documents.parsers import SUPPORTED_EXTENSIONS, content_hash
from rag_anchor.uploads.models import PreviewRecord, UploadedSource


class PreviewValidationError(ValueError):
    """Raised when upload bytes, type, or size are rejected."""


class InvalidTextEncodingError(PreviewValidationError):
    """Raised when a text upload cannot be decoded as UTF-8."""


class PreviewNotFoundError(LookupError):
    """Raised when a preview is missing or not owned by the caller."""


class PreviewConflictError(RuntimeError):
    """Raised when a preview cannot be consumed in its current state."""


def decode_text_upload(content: bytes) -> str:
    """Validate and decode the source shared by text previews and replacements."""
    if content.startswith((BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE)):
        raise InvalidTextEncodingError("upload is not valid UTF-8")
    if b"\x00" in content:
        raise PreviewValidationError("upload contains binary NUL bytes")
    if content.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF"):
        raise PreviewValidationError("upload looks like a PDF, not text")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidTextEncodingError("upload is not valid UTF-8") from exc


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _normalize_expires(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


class PreviewService:
    """PostgreSQL-backed upload preview store used by the admin API layer."""

    def __init__(self, session: Session, settings: Settings | None = None) -> None:
        self._session = session
        self._settings = settings or get_settings()

    def create(
        self,
        *,
        admin_id: str,
        knowledge_base_id: str,
        filename: str,
        content: bytes,
        media_type: str | None,
        config: ChunkConfig,
        title: str | None = None,
        source_url: str | None = None,
    ) -> PreviewRecord:
        self.delete_expired(now=_utc_now())
        derived_media_type = self._validate_upload(filename=filename, content=content)
        # Ignore client-supplied Content-Type; persist only the server-derived MIME.
        _ = media_type
        kb = self._session.get(KnowledgeBase, knowledge_base_id)
        if kb is None:
            raise PreviewValidationError(
                f"knowledge base not found: {knowledge_base_id}"
            )

        decoded = decode_text_upload(content)
        preview_id = str(uuid4())
        expires_at = _utc_now() + timedelta(seconds=self._settings.preview_ttl_seconds)
        cleaned_title = title.strip() if title and title.strip() else None
        cleaned_url = source_url.strip() if source_url and source_url.strip() else None
        row = DocumentPreview(
            id=preview_id,
            admin_id=admin_id,
            knowledge_base_id=knowledge_base_id,
            filename=filename,
            title=cleaned_title,
            source_url=cleaned_url,
            content_bytes=content,
            content_hash=content_hash(decoded),
            media_type=derived_media_type,
            status="pending",
            chunk_config_json=config.to_json_dict(),
            chunk_config_hash=config.stable_hash(),
            expires_at=expires_at,
        )
        self._session.add(row)
        self._session.flush()
        return self._to_record(row)

    def get_owned(self, preview_id: str, *, admin_id: str) -> PreviewRecord:
        self.delete_expired(now=_utc_now())
        row = self._require_owned(preview_id, admin_id=admin_id)
        return self._to_record(row)

    def get_owned_unchecked_expiry(
        self, preview_id: str, *, admin_id: str
    ) -> PreviewRecord:
        """Return owned preview without purging expired rows (conflict mapping)."""

        row = self._require_owned(preview_id, admin_id=admin_id)
        return self._to_record(row)

    def get_owned_pending(
        self, preview_id: str, *, admin_id: str, for_update: bool = False
    ) -> PreviewRecord:
        """Read the current pending preview, optionally holding a lock until commit."""

        row = self._require_owned(preview_id, admin_id=admin_id, for_update=for_update)
        self._ensure_pending(row)
        return self._to_record(row)

    def update_config(
        self,
        preview_id: str,
        *,
        admin_id: str,
        config: ChunkConfig,
    ) -> PreviewRecord:
        # Do not delete_expired first: owned-but-expired must raise conflict.
        row = self._require_owned(preview_id, admin_id=admin_id, for_update=True)
        self._ensure_pending(row)
        row.chunk_config_json = config.to_json_dict()
        row.chunk_config_hash = config.stable_hash()
        self._session.flush()
        return self._to_record(row)

    def consume(
        self,
        preview_id: str,
        *,
        admin_id: str,
        expected_content_hash: str,
        expected_config_hash: str,
    ) -> UploadedSource:
        # Do not delete_expired first: an owned-but-expired preview must raise
        # PreviewConflictError (not NotFound) so callers can distinguish expiry.
        # Lock the row so two concurrent commits cannot both observe pending and
        # create duplicate Document/Revision pairs.
        row = self._require_owned(preview_id, admin_id=admin_id, for_update=True)
        self._ensure_pending(row)
        if row.content_hash != expected_content_hash:
            raise PreviewConflictError("preview content hash mismatch")
        if row.chunk_config_hash != expected_config_hash:
            raise PreviewConflictError("preview config hash mismatch")

        decoded = decode_text_upload(bytes(row.content_bytes))
        if content_hash(decoded) != row.content_hash:
            raise PreviewConflictError("preview content hash mismatch")

        external_id = str(uuid4())
        title = (
            row.title.strip()
            if row.title and row.title.strip()
            else self._title_from(filename=row.filename, content=decoded)
        )
        source_url = (
            row.source_url.strip()
            if row.source_url and row.source_url.strip()
            else f"upload://{external_id}"
        )
        now = _utc_now()
        source = UploadedSource(
            external_id=external_id,
            title=title,
            source_url=source_url,
            content=decoded,
            content_hash=row.content_hash,
            source_updated_at=now,
            metadata={
                "filename": row.filename,
                "preview_id": row.id,
                "knowledge_base_id": row.knowledge_base_id,
                "source_type": "upload",
                **({"media_type": row.media_type} if row.media_type else {}),
            },
        )
        row.status = "consumed"
        row.committed_at = now
        self._session.flush()
        return source

    def read_owned_content(self, preview_id: str, *, admin_id: str) -> bytes:
        """Return raw upload bytes for an owned pending (or expired) preview."""

        row = self._require_owned(preview_id, admin_id=admin_id)
        return bytes(row.content_bytes)

    def delete_owned(self, preview_id: str, *, admin_id: str) -> None:
        """Soft-delete an owned pending preview so commit returns conflict."""

        # Do not delete_expired first: owned-but-expired must raise conflict.
        row = self._require_owned(preview_id, admin_id=admin_id, for_update=True)
        self._ensure_pending(row)
        row.status = "deleted"
        self._session.flush()

    def delete_expired(self, *, now: datetime) -> int:
        current = _normalize_expires(now)
        result = self._session.execute(
            delete(DocumentPreview).where(DocumentPreview.expires_at < current)
        )
        self._session.flush()
        cursor = result if isinstance(result, CursorResult) else None
        return int((cursor.rowcount if cursor is not None else 0) or 0)

    def _require_owned(
        self,
        preview_id: str,
        *,
        admin_id: str,
        for_update: bool = False,
    ) -> DocumentPreview:
        # A locking read needs the stored state even if this session cached the row.
        row = self._session.get(
            DocumentPreview,
            preview_id,
            with_for_update=for_update,
            populate_existing=for_update,
        )
        if row is None or row.admin_id != admin_id:
            raise PreviewNotFoundError(f"preview not found: {preview_id}")
        return row

    def _ensure_pending(self, row: DocumentPreview) -> None:
        if row.status != "pending":
            raise PreviewConflictError(f"preview is {row.status}")
        expires_at = _normalize_expires(row.expires_at)
        if expires_at <= _utc_now():
            raise PreviewConflictError("preview expired")

    def _validate_upload(self, *, filename: str, content: bytes) -> str:
        """Validate extension/size/content and return the server-derived MIME."""

        suffix = PurePosixPath(filename).suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            raise PreviewValidationError(f"unsupported document type: {filename}")
        if not content:
            raise PreviewValidationError("empty upload content")
        if len(content) > self._settings.preview_max_bytes:
            raise PreviewValidationError(
                f"upload exceeds max size of {self._settings.preview_max_bytes} bytes"
            )
        return self._media_type_for_extension(suffix)

    @staticmethod
    def _media_type_for_extension(suffix: str) -> str:
        if suffix in {".md", ".markdown"}:
            return "text/markdown"
        if suffix == ".txt":
            return "text/plain"
        raise PreviewValidationError(f"unsupported document type: *{suffix}")

    def _title_from(self, *, filename: str, content: str) -> str:
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped.removeprefix("# ").strip()
            if stripped:
                return stripped[:120]
        stem = PurePosixPath(filename).stem
        return stem or filename

    def _to_record(self, row: DocumentPreview) -> PreviewRecord:
        config = chunk_config_from_json(dict(row.chunk_config_json))
        return PreviewRecord(
            id=row.id,
            admin_id=row.admin_id,
            knowledge_base_id=row.knowledge_base_id,
            filename=row.filename,
            content_hash=row.content_hash,
            config=config,
            config_hash=row.chunk_config_hash,
            status=row.status,
            expires_at=_normalize_expires(row.expires_at),
            media_type=row.media_type,
            title=row.title,
            source_url=row.source_url,
        )
