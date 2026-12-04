"""Parse bounded binary input in a separate process."""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import date
from datetime import time as wall_time
from decimal import Decimal
from importlib.metadata import version
from io import BytesIO
from pathlib import PurePosixPath
from tempfile import TemporaryFile
from typing import Literal, cast
from zipfile import BadZipFile, ZipFile

from docx import Document
from docx.text.paragraph import Paragraph
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from pydantic import BaseModel, TypeAdapter, ValidationError
from pypdf import PageObject, PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DictionaryObject,
    NameObject,
    NullObject,
    PdfObject,
    StreamObject,
)

from rag_anchor.documents.chunk_config import chunk_config_from_json
from rag_anchor.documents.chunking import StructureChunker
from rag_anchor.documents.models import DocumentSection, ParsedDocument, SourceDocument
from rag_anchor.documents.parsers import (
    REPLACEMENT_TEXT_PARSER_VERSION,
    SUPPORTED_EXTENSIONS,
    EmptyDocumentError,
    parse_source,
    replacement_text_hash,
)
from rag_anchor.fingerprints import canonical_digest as canonical_digest
from rag_anchor.jobs.retry import PermanentJobError, RetryableJobError
from rag_anchor.uploads.service import (
    InvalidTextEncodingError,
    PreviewValidationError,
    decode_text_upload,
)

FileFormat = Literal["docx", "pdf", "xlsx", "md", "markdown", "txt"]
TEXT_IMPORT_FORMATS = frozenset(suffix[1:] for suffix in SUPPORTED_EXTENSIONS)
SIGNATURES: dict[str, bytes] = {
    "docx": b"PK\x03\x04",
    "pdf": b"%PDF-",
    "xlsx": b"PK\x03\x04",
}
ParseFailure = Literal[
    "invalid_document",
    "invalid_text_encoding",
    "empty_document",
    "parse_limit",
    "encrypted_document",
    "ocr_required",
]
_FAILURE_ADAPTER = TypeAdapter(ParseFailure)
MAX_PREVIEW_BYTES = 8 * 1024 * 1024
_WORKER_TIMEOUT = 60.0
_MAX_OFFICE_BYTES = 80 * 1024 * 1024
_MAX_OFFICE_MEMBERS = 2048
_MAX_CHUNKS = 4000
MAX_PDF_PAGES = 200
_MAX_PDF_OBJECTS = 2048
_MAX_XLSX_SHEETS = 50
MAX_XLSX_CELLS = 100_000
_MAX_FORMULA_WARNINGS = 100


class BinaryParseError(PermanentJobError):
    def __init__(self, reason: ParseFailure) -> None:
        super().__init__(reason)
        self.reason = reason


class BinaryInput(BaseModel):
    import_id: str
    file_format: FileFormat
    title: str
    chunk_config: dict[str, object]
    size_bytes: int
    filename: str | None = None


class PdfReadInput(BaseModel):
    scan_pdf_pages: Literal[True] = True
    size_bytes: int


class PdfPage(BaseModel):
    kind: Literal["text", "scan", "empty", "unreadable"]
    width: float
    height: float
    rotation: int
    text: str = ""


class PdfPages(BaseModel):
    pages: tuple[PdfPage, ...]
    signed: bool

    @property
    def candidate_pages(self) -> tuple[int, ...]:
        return tuple(i for i, page in enumerate(self.pages, 1) if page.kind == "scan")


class SourceSection(BaseModel):
    text: str
    kind: str
    heading_path: tuple[str, ...]
    source_location: dict[str, object] | None


class PreviewChunk(BaseModel):
    position: int
    content: str
    token_count: int
    heading_path: tuple[str, ...]
    source_location: dict[str, object] | None
    metadata: dict[str, str]


class PdfOcrSummary(BaseModel):
    engine: str
    candidate_pages: tuple[int, ...]
    recognized_pages: tuple[int, ...]
    unread_pages: tuple[int, ...]


class BinaryPreview(BaseModel):
    content_hash: str
    parser_version: str
    sections: list[SourceSection]
    chunks: list[PreviewChunk]
    warnings: list[str]
    pdf_ocr: PdfOcrSummary | None = None

    @property
    def omitted_fields(self) -> set[str]:
        # Keep the exact serialization used by previously issued fingerprints.
        return {"pdf_ocr"} if self.pdf_ocr is None else set()


def validate_office_package(content: bytes, document_part: str) -> None:
    with ZipFile(BytesIO(content)) as package:
        parts = package.infolist()
        if (
            len(parts) > _MAX_OFFICE_MEMBERS
            or sum(part.file_size for part in parts) > _MAX_OFFICE_BYTES
        ):
            raise BinaryParseError("parse_limit")
        names = set(package.namelist())
        if (
            len(parts) != len(names)
            or not {"[Content_Types].xml", document_part} <= names
        ):
            raise BinaryParseError("invalid_document")

        read_bytes = 0
        for part in parts:
            path = PurePosixPath(part.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in part.filename
                or part.flag_bits & 1
                or path.name.casefold() == "vbaproject.bin"
            ):
                raise BinaryParseError("invalid_document")
            if part.is_dir():
                continue
            with package.open(part) as stream:
                tail = b""
                while block := stream.read(64 * 1024):
                    read_bytes += len(block)
                    if read_bytes > _MAX_OFFICE_BYTES:
                        raise BinaryParseError("parse_limit")
                    if path.suffix in {".xml", ".rels"}:
                        window = (tail + block).replace(b"\x00", b"").lower()
                        if b"<!doctype" in window or b"<!entity" in window:
                            raise BinaryParseError("invalid_document")
                        if (
                            path.name == "[Content_Types].xml"
                            and b"macroenabled" in window
                        ):
                            raise BinaryParseError("invalid_document")
                        tail = (tail + block)[-64:]


def _docx_sections(content: bytes) -> Iterator[DocumentSection]:
    validate_office_package(content, "word/document.xml")
    document = Document(BytesIO(content))
    headings: dict[int, str] = {}
    for ordinal, item in enumerate(document.iter_inner_content(), 1):
        if isinstance(item, Paragraph):
            text = item.text.strip()
            if not text:
                continue
            style_name = (item.style.name or "") if item.style is not None else ""
            style_heading = re.fullmatch(r"Heading ([1-9])", style_name)
            outline = item._p.xpath("w:pPr/w:outlineLvl/@w:val")  # pyright: ignore[reportPrivateUsage]
            level = (
                int(str(outline[0])) + 1
                if outline and str(outline[0]) in set("012345678")
                else int(style_heading[1])
                if style_heading
                else None
            )
            kind = "paragraph"
            if level is not None:
                headings = {k: v for k, v in headings.items() if k < level}
                headings[level] = text
                kind = "heading"
            elif item._p.xpath("w:pPr/w:numPr"):  # pyright: ignore[reportPrivateUsage]
                kind = "list"
            yield DocumentSection(
                tuple(headings.values()),
                text,
                kind,
                {"kind": "docx", "section_kind": "paragraph", "ordinal": ordinal},
            )
        else:
            for row_number, row in enumerate(item.rows, 1):
                cells = [cell.text.strip() for cell in row.cells]
                if any(cells):
                    yield DocumentSection(
                        tuple(headings.values()),
                        " | ".join(cells),
                        "table",
                        {
                            "kind": "docx",
                            "section_kind": "table",
                            "ordinal": ordinal,
                            "row_start": row_number,
                            "row_end": row_number,
                        },
                    )


def _pdf_contains_image(page: PageObject, reader: PdfReader) -> bool:
    contents = page.get_contents()
    if contents is None:
        return False
    pending: list[tuple[StreamObject, PdfObject | None]] = [
        (contents, page.get("/Resources"))
    ]
    seen: set[tuple[int, NameObject]] = set()
    while pending:
        stream, resource_reference = pending.pop()
        resources = (
            resource_reference.get_object() if resource_reference is not None else None
        )
        reference = (
            resources.get("/XObject")
            if isinstance(resources, DictionaryObject)
            else None
        )
        objects = reference.get_object() if reference is not None else None
        content = (
            stream
            if isinstance(stream, ContentStream)
            else ContentStream(stream, reader)
        )
        for operands, operator in content.operations:
            if operator == b"INLINE IMAGE":
                return True
            if (
                operator != b"Do"
                or not isinstance(objects, DictionaryObject)
                or not operands
                or not isinstance(name := operands[0], NameObject)
            ):
                continue
            identity = (id(resources), name)
            if identity in seen:
                continue
            seen.add(identity)
            if len(seen) > _MAX_PDF_OBJECTS:
                raise BinaryParseError("parse_limit")
            reference = objects.get(name)
            obj = reference.get_object() if reference is not None else None
            if not isinstance(obj, StreamObject):
                continue
            if obj.get("/Subtype") == "/Image":
                return True
            if obj.get("/Subtype") == "/Form":
                pending.append((obj, obj.get("/Resources", resource_reference)))
    return False


def _checked_pdf(raw: bytes) -> PdfReader:
    reader = PdfReader(BytesIO(raw))
    if reader.is_encrypted:
        raise BinaryParseError("encrypted_document")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise BinaryParseError("parse_limit")
    return reader


def pdf_section(number: int, text: str) -> DocumentSection:
    return DocumentSection(
        (),
        text,
        "paragraph",
        {"kind": "pdf", "page_start": number, "page_end": number},
    )


def _pdf_sections(raw: bytes, warnings: list[str]) -> Iterator[DocumentSection]:
    reader = _checked_pdf(raw)
    readable = False
    scanned = False
    damaged = False
    for number, page in enumerate(reader.pages, 1):
        try:
            text = page.extract_text().strip()
            has_images = not text and _pdf_contains_image(page, reader)
        except PyPdfError:
            warnings.append(f"第 {number} 页读取失败。")
            damaged = True
            continue
        if not text:
            suffix = "，可能需要 OCR" if has_images else ""
            warnings.append(f"第 {number} 页未提取到文字{suffix}。")
            scanned = scanned or has_images
            continue
        readable = True
        yield pdf_section(number, text)
    if not readable:
        if scanned:
            raise BinaryParseError("ocr_required")
        if damaged:
            raise BinaryParseError("invalid_document")


def _is_signed_pdf(reader: PdfReader) -> bool:
    permissions = reader.root_object.get("/Perms")
    permissions = permissions.get_object() if permissions is not None else None
    if isinstance(permissions, DictionaryObject):
        signature = permissions.get("/DocMDP")
        if signature is not None and not isinstance(signature.get_object(), NullObject):
            return True
    form = reader.root_object.get("/AcroForm")
    form = form.get_object() if form is not None else None
    if not isinstance(form, DictionaryObject):
        return False
    fields = form.get("/Fields")
    fields = fields.get_object() if fields is not None else None
    if not isinstance(fields, ArrayObject):
        return False
    pending: list[tuple[PdfObject, bool]] = [(field, False) for field in fields]
    seen: set[tuple[int, bool]] = set()
    inspected = 0
    while pending:
        reference, inherited = pending.pop()
        inspected += 1
        if inspected > _MAX_PDF_OBJECTS:
            raise BinaryParseError("parse_limit")
        field = reference.get_object()
        identity = (id(field), inherited)
        if not isinstance(field, DictionaryObject) or identity in seen:
            continue
        seen.add(identity)
        field_type = field.get("/FT")
        signed = inherited if field_type is None else field_type.get_object() == "/Sig"
        if signed:
            value = field.get("/V")
            if value is not None and not isinstance(value.get_object(), NullObject):
                return True
        kids = field.get("/Kids")
        kids = kids.get_object() if kids is not None else None
        if isinstance(kids, ArrayObject):
            pending.extend((child, signed) for child in kids)
    return False


def _read_pdf(raw: bytes) -> PdfPages:
    if not raw.startswith(SIGNATURES["pdf"]):
        raise BinaryParseError("invalid_document")
    reader = _checked_pdf(raw)
    pages: list[PdfPage] = []
    for page in reader.pages:
        width = float(page.cropbox.width) * float(page.user_unit)
        height = float(page.cropbox.height) * float(page.user_unit)
        if not all(math.isfinite(value) and value > 0 for value in (width, height)):
            raise BinaryParseError("invalid_document")
        kind: Literal["text", "scan", "empty", "unreadable"]
        try:
            text = page.extract_text().strip()
            if text:
                kind = "text"
            elif _pdf_contains_image(page, reader):
                kind = "scan"
            else:
                kind = "empty"
        except PyPdfError:
            text = ""
            kind = "unreadable"
        pages.append(
            PdfPage(
                kind=kind,
                text=text,
                width=width,
                height=height,
                rotation=page.rotation % 360,
            )
        )
    signed = any(page.kind == "scan" for page in pages) and _is_signed_pdf(reader)
    return PdfPages(pages=tuple(pages), signed=signed)


def _number_format_section(excel_format: str, number: Decimal) -> str:
    sections: list[str] = []
    start = 0
    quoted = False
    characters = iter(enumerate(excel_format))
    for index, char in characters:
        if char == '"':
            quoted = not quoted
        elif not quoted:
            if char in r"\_*":
                next(characters, None)
            elif char == ";":
                sections.append(excel_format[start:index])
                start = index + 1
    sections.append(excel_format[start:])
    if any(re.search(r"\[[<>=]", part) for part in sections[:3]):
        # Conditional formats don't use the normal positive / negative / zero order.
        return ""
    if number < 0 and len(sections) >= 2:
        return sections[1]
    if number == 0 and len(sections) >= 3:
        return sections[2]
    return sections[0]


def _cell_text(value: object, excel_format: str) -> str:
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (date, wall_time)):
        return value.isoformat()
    if not isinstance(value, (int, float)):
        return str(value)

    number = Decimal(str(value))
    if not number.is_finite():
        return str(value)
    pattern = _number_format_section(excel_format, number)
    pattern = re.sub(r"\[(?:[a-z]+|Color\d+)\]", "", pattern, flags=re.IGNORECASE)
    pattern = pattern.removeprefix("(").removesuffix(")").lstrip("+-")
    fraction = re.search(r"\.([0#]+)", pattern)
    digits = len(fraction[1]) if fraction else 0
    if re.fullmatch(r"[#0,.]+%", pattern):
        return f"{number * 100:.{digits}f}%"
    locale_currency = re.search(r"\[\$([^-\]]+)", pattern)
    currency = re.search(r"[$€£¥￥]", re.sub(r"\[[^\]]*\]", "", pattern))
    grouping = "," if "," in pattern else ""
    if locale_currency or currency:
        symbol = (
            locale_currency[1] if locale_currency else currency[0] if currency else ""
        )
        sign = "-" if number < 0 else ""
        return f"{sign}{symbol}{abs(number):{grouping}.{digits}f}"
    if re.fullmatch(r"[#0,.]+", pattern):
        if fraction or ("," in pattern):
            return f"{number:{grouping}.{digits}f}"
    return str(value)


def _cell_range(columns: dict[int, str], row: int) -> str:
    first = f"{get_column_letter(min(columns))}{row}"
    last = f"{get_column_letter(max(columns))}{row}"
    return first if first == last else f"{first}:{last}"


def _xlsx_sections(raw: bytes, warnings: list[str]) -> Iterator[DocumentSection]:
    validate_office_package(raw, "xl/workbook.xml")
    scanned = 0
    missing_caches = 0
    has_formulas = False
    with (
        closing(
            load_workbook(
                BytesIO(raw), read_only=True, data_only=True, keep_links=False
            )
        ) as values,
        closing(
            load_workbook(
                BytesIO(raw), read_only=True, data_only=False, keep_links=False
            )
        ) as formulas,
    ):
        visible = [
            sheet for sheet in values.worksheets if sheet.sheet_state == "visible"
        ]
        if len(visible) > _MAX_XLSX_SHEETS:
            raise BinaryParseError("parse_limit")
        for sheet in visible:
            cached_sheet = cast(ReadOnlyWorksheet, sheet)
            formula_sheet = cast(ReadOnlyWorksheet, formulas[sheet.title])
            cached_sheet.reset_dimensions()
            formula_sheet.reset_dimensions()
            headers: dict[int, str] = {}
            header_range: str | None = None
            seen_first_row = False
            for row_number, (cached, original) in enumerate(
                zip(cached_sheet.iter_rows(), formula_sheet.iter_rows(), strict=True), 1
            ):
                scanned += max(1, len(cached))
                if scanned > MAX_XLSX_CELLS:
                    raise BinaryParseError("parse_limit")
                cells: dict[int, str] = {}
                text_only = True
                for column, (cell, source) in enumerate(
                    zip(cached, original, strict=True), 1
                ):
                    value = cell.value
                    if source.data_type == "f":
                        has_formulas = True
                        text_only = False
                        if value is None:
                            missing_caches += 1
                            if missing_caches <= _MAX_FORMULA_WARNINGS:
                                address = f"{get_column_letter(column)}{row_number}"
                                warnings.append(
                                    f"{sheet.title}!{address} 公式缺少缓存值。"
                                )
                    if value is not None:
                        rendered = _cell_text(value, cell.number_format).strip()
                        if rendered:
                            cells[column] = rendered
                            text_only = text_only and isinstance(value, str)
                if not cells:
                    continue

                location: dict[str, object] = {
                    "kind": "xlsx",
                    "sheet": sheet.title,
                    "range": _cell_range(cells, row_number),
                }
                if not seen_first_row:
                    if text_only:
                        headers = cells.copy()
                        header_range = _cell_range(cells, row_number)
                    text = " | ".join(cells.values())
                    seen_first_row = True
                else:
                    if header_range is not None and headers.keys() & cells.keys():
                        location["header_range"] = header_range
                    text = " | ".join(
                        f"{headers[column]} {value}" if column in headers else value
                        for column, value in cells.items()
                    )
                yield DocumentSection((sheet.title,), text, "table", location)
    if has_formulas:
        warnings.append("公式使用文件中保存的缓存值。")
    if missing_caches > _MAX_FORMULA_WARNINGS:
        remaining = missing_caches - _MAX_FORMULA_WARNINGS
        warnings.append(f"另有 {remaining} 个公式缺少缓存值。")


def _make_preview(spec: BinaryInput, raw: bytes) -> BinaryPreview:
    if spec.file_format in TEXT_IMPORT_FORMATS:
        try:
            text = decode_text_upload(raw)
            parsed = parse_source(
                SourceDocument(
                    source_type="upload",
                    external_id=spec.import_id,
                    title=spec.title,
                    source_url="",
                    content=text,
                    source_updated_at=None,
                    metadata={
                        "filename": spec.filename or f"upload.{spec.file_format}",
                        "source_type": "upload",
                    },
                )
            )
        except InvalidTextEncodingError as exc:
            raise BinaryParseError("invalid_text_encoding") from exc
        except PreviewValidationError as exc:
            raise BinaryParseError("invalid_document") from exc
        except EmptyDocumentError as exc:
            raise BinaryParseError("empty_document") from exc
        return make_document_preview(
            import_id=spec.import_id,
            title=spec.title,
            chunk_config=spec.chunk_config,
            sections=parsed.sections,
            parser_version=REPLACEMENT_TEXT_PARSER_VERSION,
            warnings=[],
            parsed_text=replace(
                parsed, content_hash=replacement_text_hash(text, spec.file_format)
            ),
        )

    warnings: list[str] = []
    parser_revision = 1
    if spec.file_format == "pdf":
        sections = tuple(_pdf_sections(raw, warnings))
        parser_package = "pypdf"
    elif spec.file_format == "xlsx":
        sections = tuple(_xlsx_sections(raw, warnings))
        parser_package = "openpyxl"
        parser_revision = 2
    else:
        sections = tuple(_docx_sections(raw))
        parser_package = "python-docx"
    return make_document_preview(
        import_id=spec.import_id,
        title=spec.title,
        chunk_config=spec.chunk_config,
        sections=sections,
        parser_version=f"{parser_package}/{version(parser_package)}:{parser_revision}",
        warnings=warnings,
    )


def make_document_preview(
    *,
    import_id: str,
    title: str,
    chunk_config: dict[str, object],
    sections: tuple[DocumentSection, ...],
    parser_version: str,
    warnings: list[str],
    pdf_ocr: PdfOcrSummary | None = None,
    parsed_text: ParsedDocument | None = None,
) -> BinaryPreview:
    if not sections:
        raise BinaryParseError("empty_document")
    preview = BinaryPreview(
        content_hash="0" * 64,
        parser_version=parser_version,
        sections=[],
        chunks=[],
        warnings=warnings,
        pdf_ocr=pdf_ocr,
    )
    remaining = MAX_PREVIEW_BYTES - len(
        preview.model_dump_json(exclude=preview.omitted_fields).encode()
    )
    for section in sections:
        source = SourceSection(
            text=section.text,
            kind=section.kind,
            heading_path=section.heading_path,
            source_location=section.source_location,
        )
        remaining -= len(source.model_dump_json().encode()) + int(
            bool(preview.sections)
        )
        if remaining < 0:
            raise BinaryParseError("parse_limit")
        preview.sections.append(source)
    preview.content_hash = (
        parsed_text.content_hash
        if parsed_text
        else canonical_digest(
            {
                "version": 1,
                "title": title,
                "sections": [
                    section.model_dump(mode="json") for section in preview.sections
                ],
            }
        )
    )
    document = parsed_text or ParsedDocument(
        external_id=import_id,
        title=title,
        source_url="",
        sections=sections,
        content_hash=preview.content_hash,
        metadata={},
    )
    chunker = StructureChunker(chunk_config_from_json(chunk_config))
    for draft in chunker.iter_chunks(document):
        if len(preview.chunks) >= _MAX_CHUNKS:
            raise BinaryParseError("parse_limit")
        chunk = PreviewChunk(
            position=draft.position,
            content=draft.text,
            token_count=draft.token_count,
            heading_path=draft.heading_path,
            source_location=draft.source_location,
            metadata=dict(draft.metadata),
        )
        remaining -= len(chunk.model_dump_json().encode()) + int(bool(preview.chunks))
        if remaining < 0:
            raise BinaryParseError("parse_limit")
        preview.chunks.append(chunk)
    return preview


def parse_in_subprocess(
    spec: BinaryInput, content: bytes, *, checkpoint: Callable[[], None]
) -> BinaryPreview:
    return BinaryPreview.model_validate_json(
        _run_parser(spec, content, checkpoint=checkpoint)
    )


def read_pdf_in_subprocess(
    content: bytes, *, checkpoint: Callable[[], None]
) -> PdfPages:
    return PdfPages.model_validate_json(
        _run_parser(
            PdfReadInput(size_bytes=len(content)), content, checkpoint=checkpoint
        )
    )


def _run_parser(
    spec: BinaryInput | PdfReadInput, content: bytes, *, checkpoint: Callable[[], None]
) -> bytes:
    deadline = time.monotonic() + _WORKER_TIMEOUT
    try:
        with TemporaryFile() as input_file:
            input_file.write(spec.model_dump_json().encode() + b"\n")
            input_file.write(content)
            input_file.seek(0)
            with subprocess.Popen(
                [sys.executable, "-m", "rag_anchor.uploads.binary"],
                stdin=input_file,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={"PYTHONDONTWRITEBYTECODE": "1"},
            ) as child:
                try:
                    while True:
                        checkpoint()
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise BinaryParseError("parse_limit")
                        try:
                            output, _ = child.communicate(timeout=min(remaining, 0.3))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.communicate()
    except OSError as exc:
        raise RetryableJobError("parser_process_unavailable") from exc
    if child.returncode == 0:
        return output
    if child.returncode == 2:
        raise BinaryParseError(_FAILURE_ADAPTER.validate_json(output))
    if child.returncode < 0:
        raise BinaryParseError("parse_limit")
    raise PermanentJobError("parser_failed")


def _main() -> int:
    if sys.platform.startswith("linux"):
        import resource

        memory = 512 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    try:
        header = sys.stdin.buffer.readline(8192)
        scan_pdf_pages = "scan_pdf_pages" in json.loads(header)
        spec = (
            PdfReadInput.model_validate_json(header)
            if scan_pdf_pages
            else BinaryInput.model_validate_json(header)
        )
        raw = sys.stdin.buffer.read(spec.size_bytes + 1)
        if len(raw) != spec.size_bytes:
            raise BinaryParseError("invalid_document")
        result = (
            _read_pdf(raw)
            if isinstance(spec, PdfReadInput)
            else _make_preview(spec, raw)
        )
        exclude = result.omitted_fields if isinstance(result, BinaryPreview) else None
        payload = result.model_dump_json(exclude=exclude).encode()
        if len(payload) > MAX_PREVIEW_BYTES:
            raise BinaryParseError("parse_limit")
    except BinaryParseError as exc:
        sys.stdout.buffer.write(json.dumps(exc.reason).encode())
        return 2
    except MemoryError:
        sys.stdout.buffer.write(b'"parse_limit"')
        return 2
    except (
        BadZipFile,
        ValidationError,
        ValueError,
        LookupError,
        OSError,
        RecursionError,
        SyntaxError,
        PyPdfError,
        InvalidFileException,
    ):
        sys.stdout.buffer.write(b'"invalid_document"')
        return 2
    sys.stdout.buffer.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
