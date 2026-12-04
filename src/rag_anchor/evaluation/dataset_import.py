"""Normalize bounded CSV and Excel imports for evaluation datasets."""

from __future__ import annotations

import csv
import re
from collections.abc import Generator, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import PurePath
from typing import Literal, cast
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet._read_only import ReadOnlyWorksheet
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from rag_anchor.rag.document_scope import DocumentScope
from rag_anchor.uploads.binary import (
    MAX_XLSX_CELLS,
    BinaryParseError,
    validate_office_package,
)

HEADERS = {
    "case_id": "题号",
    "user_input": "问题",
    "reference": "参考答案",
    "expected_document": "预期文档",
    "evidence_anchor": "原文依据",
    "expected_no_answer": "是否应无答案",
}
EXTRA_EVIDENCE_COLUMNS = range(2, 6)
OPTIONAL_HEADERS = {
    field: label
    for number in EXTRA_EVIDENCE_COLUMNS
    for field, label in (
        (f"expected_document_{number}", f"预期文档{number}"),
        (f"evidence_anchor_{number}", f"原文依据{number}"),
        (f"equivalent_anchors_{number}", f"等价原文{number}"),
    )
} | {"equivalent_anchors": "等价原文", "document_ids": "限定文档ID"}
ALIASES = {
    **{label: name for name, label in (HEADERS | OPTIONAL_HEADERS).items()},
    "question": "user_input",
    "ground_truth": "reference",
}
_MAX_CSV_COLUMNS = 32
_MAX_CSV_CELL_CHARS = 8000
_MAX_EQUIVALENT_ANCHORS = 4
_MAX_EQUIVALENT_ANCHOR_CHARS = 2000
_NUMBERED_EVIDENCE_HEADER = re.compile(
    r"(?:预期文档|原文依据|等价原文|expected_document_|evidence_anchor_|equivalent_anchors_)[0-9]+"
)
_DOCUMENT_SCOPE_INPUT: TypeAdapter[DocumentScope] = TypeAdapter(DocumentScope)
_ANSWER_FIELDS = ("reference", "expected_document", "evidence_anchor")


@dataclass(frozen=True, slots=True)
class ImportIssue:
    row: int | None
    field: str
    message: str


@dataclass(frozen=True, slots=True)
class InvalidCell:
    message: str


class EvaluationImportError(ValueError):
    def __init__(
        self, issues: Sequence[ImportIssue], *, valid_count: int = 0, status: int = 422
    ) -> None:
        super().__init__(
            "evaluation_import_limit" if status == 413 else "invalid_dataset"
        )
        self.issues = issues
        self.valid_count = valid_count
        self.status = status


class EvidenceRequirement(BaseModel):
    expected_document: str
    evidence_anchor: str
    equivalent_anchors: tuple[str, ...] = ()
    source_column: int = Field(default=1, exclude=True)

    def anchors(self) -> tuple[str, ...]:
        return (self.evidence_anchor, *self.equivalent_anchors)


class DatasetCaseInput(BaseModel):
    case_id: str
    source_row: int
    user_input: str
    reference: str | None
    expected_document: str | None
    evidence_anchor: str | None
    expected_no_answer: bool
    document_ids: DocumentScope | None = None
    additional_evidence: tuple[EvidenceRequirement, ...] = ()
    equivalent_anchors: tuple[str, ...] = ()

    def has_equivalent_evidence(self) -> bool:
        return bool(self.equivalent_anchors) or any(
            item.equivalent_anchors for item in self.additional_evidence
        )

    def has_detailed_evidence(self) -> bool:
        return bool(self.additional_evidence or self.equivalent_anchors)

    def requirements(self) -> tuple[EvidenceRequirement, ...]:
        if self.expected_document is None or self.evidence_anchor is None:
            return ()
        return (
            EvidenceRequirement(
                expected_document=self.expected_document,
                evidence_anchor=self.evidence_anchor,
                equivalent_anchors=self.equivalent_anchors,
            ),
            *self.additional_evidence,
        )


@dataclass(frozen=True, slots=True)
class ParsedDataset:
    cases: tuple[DatasetCaseInput, ...]
    issues: tuple[ImportIssue, ...]


def template_csv() -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(
        [
            *HEADERS.values(),
            "预期文档2",
            "原文依据2",
            "等价原文",
            "等价原文2",
            "限定文档ID",
        ]
    )
    writer.writerow(
        [
            "Q01",
            "报告保留多久且谁负责归档？",
            "保留 14 天并由值班员归档",
            "测试服务手册",
            "报告保留 14 天",
            "否",
            "归档流程",
            "值班员负责归档",
            "报告的保留期限为 14 天\n报告保留两周",
            "",
            "",
        ]
    )
    writer.writerow(
        ["Q02", "测试服务的周末值班电话是什么？", "", "", "", "是", "", "", "", "", ""]
    )
    return output.getvalue().encode("utf-8-sig")


def normalize_evidence(text: str) -> str:
    return " ".join(text.split())


def _limit(row: int | None, field: str, message: str) -> EvaluationImportError:
    return EvaluationImportError([ImportIssue(row, field, message)], status=413)


def _csv_rows(content: bytes) -> Generator[Sequence[str], None, None]:
    with TextIOWrapper(BytesIO(content), encoding="utf-8-sig", newline="") as stream:
        for number, row in enumerate(csv.reader(stream, strict=True), 1):
            if len(row) > _MAX_CSV_COLUMNS:
                raise _limit(number, "file", "CSV 每行最多允许 32 列")
            for index, cell in enumerate(row):
                if len(cell) > _MAX_CSV_CELL_CHARS:
                    raise _limit(
                        number, str(index + 1), "CSV 单元格最多允许 8,000 个字符"
                    )
            yield row


def _xlsx_rows(content: bytes) -> Generator[Sequence[str | InvalidCell], None, None]:
    validate_office_package(content, "xl/workbook.xml")
    with closing(
        load_workbook(
            BytesIO(content), read_only=True, data_only=False, keep_links=False
        )
    ) as workbook:
        if not workbook.worksheets:
            return
        sheet = cast(ReadOnlyWorksheet, workbook.worksheets[0])
        sheet.reset_dimensions()
        scanned = 0
        for row_number, cells in enumerate(sheet.iter_rows(), 1):
            scanned += max(1, len(cells))
            if scanned > MAX_XLSX_CELLS:
                raise _limit(row_number, "file", "工作表超出扫描单元格上限")
            values: list[str | InvalidCell] = []
            for cell in cells:
                value = cell.value
                if cell.data_type in {"f", "e"}:
                    values.append(
                        InvalidCell("请输入文本或布尔值，公式和错误单元格需修正")
                    )
                elif value is None:
                    values.append("")
                elif isinstance(value, bool):
                    values.append("true" if value else "false")
                elif isinstance(value, str):
                    values.append(value)
                else:
                    values.append(InvalidCell("请输入文本或布尔值"))
            yield values


def _columns(row: Sequence[str | InvalidCell]) -> dict[str, int]:
    positions: dict[str, int] = {}
    issues: list[ImportIssue] = []
    for index, cell in enumerate(row):
        if isinstance(cell, InvalidCell):
            issues.append(ImportIssue(1, str(index + 1), cell.message))
            continue
        name = cell.strip()
        field = ALIASES.get(name, name)
        if field in HEADERS or field in OPTIONAL_HEADERS:
            if field in positions:
                issues.append(ImportIssue(1, field, "表头重复或与别名冲突"))
            positions[field] = index
        elif _NUMBERED_EVIDENCE_HEADER.fullmatch(name):
            issues.append(ImportIssue(1, name, "附加证据列的编号仅支持 2 到 5"))
    for required in HEADERS:
        if required not in positions:
            issues.append(ImportIssue(1, required, "缺少必填表头"))
    if issues:
        raise EvaluationImportError(issues)
    return positions


def _extra_evidence(
    number: int, values: dict[str, str], no_answer: bool
) -> tuple[tuple[EvidenceRequirement, ...], list[ImportIssue]]:
    items: list[EvidenceRequirement] = []
    issues: list[ImportIssue] = []
    seen = {
        (values["expected_document"], normalize_evidence(values["evidence_anchor"]))
    }
    for index in EXTRA_EVIDENCE_COLUMNS:
        doc_field = f"expected_document_{index}"
        anchor_field = f"evidence_anchor_{index}"
        document, anchor = values.get(doc_field, ""), values.get(anchor_field, "")
        if not (document or anchor):
            continue
        if no_answer:
            issues.extend(
                ImportIssue(number, field, "应无答案题的此列需留空")
                for field, value in ((doc_field, document), (anchor_field, anchor))
                if value
            )
        elif not document or not anchor:
            issues.append(
                ImportIssue(
                    number,
                    anchor_field if document else doc_field,
                    "附加证据须填写文档和原文",
                )
            )
        elif (document, normalize_evidence(anchor)) in seen:
            issues.append(ImportIssue(number, anchor_field, "同一题的原文依据重复"))
        else:
            seen.add((document, normalize_evidence(anchor)))
            items.append(
                EvidenceRequirement(
                    expected_document=document,
                    evidence_anchor=anchor,
                    source_column=index,
                )
            )
    return tuple(items), issues


def _add_equivalent_anchors(
    number: int,
    values: dict[str, str],
    no_answer: bool,
    primary: EvidenceRequirement | None,
    extra: tuple[EvidenceRequirement, ...],
) -> tuple[dict[int, tuple[str, ...]], list[ImportIssue]]:
    requirements = {item.source_column: item for item in extra}
    if primary is not None:
        requirements[1] = primary
    seen = {
        (item.expected_document, normalize_evidence(item.evidence_anchor))
        for item in requirements.values()
    }
    alternatives: dict[int, tuple[str, ...]] = {}
    issues: list[ImportIssue] = []
    for index in (1, *EXTRA_EVIDENCE_COLUMNS):
        field = "equivalent_anchors" if index == 1 else f"equivalent_anchors_{index}"
        cell = values.get(field, "")
        if not cell:
            continue
        requirement = requirements.get(index)
        if no_answer:
            issues.append(ImportIssue(number, field, "应无答案题的此列需留空"))
            continue
        if requirement is None:
            issues.append(ImportIssue(number, field, "请先填写本组的文档和原文依据"))
            continue
        anchors = tuple(line.strip() for line in cell.splitlines() if line.strip())
        if len(anchors) > _MAX_EQUIVALENT_ANCHORS or any(
            len(anchor) > _MAX_EQUIVALENT_ANCHOR_CHARS for anchor in anchors
        ):
            issues.append(
                ImportIssue(
                    number, field, "每组最多填写 4 段等价原文，每段最多 2,000 字符"
                )
            )
            continue
        for anchor in anchors:
            key = (requirement.expected_document, normalize_evidence(anchor))
            if key in seen:
                issues.append(ImportIssue(number, field, "同一题的原文依据重复"))
                break
            seen.add(key)
        else:
            alternatives[index] = anchors
    return alternatives, issues


def _case(
    number: int, values: dict[str, str], seen: set[str]
) -> tuple[DatasetCaseInput | None, list[ImportIssue]]:
    issues: list[ImportIssue] = []
    case_id = values["case_id"]
    if not 1 <= len(case_id) <= 128:
        issues.append(ImportIssue(number, "case_id", "题号长度须为 1 到 128 个字符"))
    elif case_id in seen:
        issues.append(ImportIssue(number, "case_id", "同一版本内题号重复"))
    else:
        seen.add(case_id)
    if not 1 <= len(values["user_input"]) <= 2000:
        issues.append(
            ImportIssue(number, "user_input", "问题长度须为 1 到 2,000 个字符")
        )

    flag = values["expected_no_answer"].casefold()
    no_answer = flag in {"是", "true"}
    if flag not in {"是", "否", "true", "false"}:
        issues.append(ImportIssue(number, "expected_no_answer", "请选择是或否"))
    else:
        for field in _ANSWER_FIELDS:
            if no_answer and values[field]:
                issues.append(ImportIssue(number, field, "应无答案题的此列需留空"))
            if not no_answer and not values[field]:
                issues.append(ImportIssue(number, field, "有答案题须填写此列"))

    extra, extra_issues = _extra_evidence(number, values, no_answer)
    issues.extend(extra_issues)
    document, anchor = values["expected_document"], values["evidence_anchor"]
    primary = (
        EvidenceRequirement(expected_document=document, evidence_anchor=anchor)
        if document and anchor
        else None
    )
    alternatives, alternative_issues = _add_equivalent_anchors(
        number, values, no_answer, primary, extra
    )
    issues.extend(alternative_issues)
    scope: DocumentScope | None = None
    if cell := values.get("document_ids", ""):
        try:
            scope = _DOCUMENT_SCOPE_INPUT.validate_python(
                [value.strip() for value in re.split(r"[,\n]", cell)]
            )
        except ValidationError:
            issues.append(
                ImportIssue(
                    number,
                    "document_ids",
                    "请填写 1 到 50 个不重复的文档 ID，用逗号或换行分隔",
                )
            )
    if issues:
        return None, issues
    return DatasetCaseInput(
        case_id=case_id,
        source_row=number,
        user_input=values["user_input"],
        reference=values["reference"] or None,
        expected_document=values["expected_document"] or None,
        evidence_anchor=values["evidence_anchor"] or None,
        expected_no_answer=no_answer,
        document_ids=scope,
        equivalent_anchors=alternatives.get(1, ()),
        additional_evidence=tuple(
            item.model_copy(
                update={"equivalent_anchors": alternatives.get(item.source_column, ())}
            )
            for item in extra
        ),
    ), []


def _read_rows(
    rows: Iterator[Sequence[str | InvalidCell]], *, max_cases: int
) -> ParsedDataset:
    cases: list[DatasetCaseInput] = []
    issues: list[ImportIssue] = []
    seen: set[str] = set()
    columns: dict[str, int] | None = None
    total_cases = 0
    for number, row in enumerate(rows, 1):
        if number > 1 + 10 * max_cases:
            raise _limit(number, "file", "评测集超出扫描行数上限")
        if columns is None:
            columns = _columns(row)
            continue
        if all(isinstance(cell, str) and not cell.strip() for cell in row):
            continue
        total_cases += 1
        if total_cases > max_cases:
            raise _limit(number, "file", f"每个版本最多允许 {max_cases} 道题")

        errors: list[ImportIssue] = []
        for index, cell in enumerate(row):
            if isinstance(cell, InvalidCell):
                errors.append(ImportIssue(number, str(index + 1), cell.message))
            elif "\x00" in cell:
                errors.append(
                    ImportIssue(number, str(index + 1), "请移除单元格中的空字符")
                )
        if errors:
            issues.extend(errors)
            continue
        values = {
            field: cast(str, row[index]).strip() if index < len(row) else ""
            for field, index in columns.items()
        }
        case, errors = _case(number, values, seen)
        issues.extend(errors)
        if case is not None:
            cases.append(case)
    if not cases and not issues:
        issues.append(ImportIssue(None, "file", "评测集必须包含至少一道题"))
    return ParsedDataset(tuple(cases), tuple(issues))


def parse_dataset(filename: str, content: bytes, *, max_cases: int) -> ParsedDataset:
    suffix = PurePath(filename).suffix.casefold()
    kind: Literal["csv", "xlsx"]
    if suffix == ".csv":
        kind = "csv"
    elif suffix == ".xlsx":
        kind = "xlsx"
    else:
        raise EvaluationImportError(
            [ImportIssue(None, "file", "请上传 CSV 或 Excel 文件")]
        )
    try:
        with closing(
            _csv_rows(content) if kind == "csv" else _xlsx_rows(content)
        ) as rows:
            return _read_rows(rows, max_cases=max_cases)
    except EvaluationImportError:
        raise
    except BinaryParseError as exc:
        if exc.reason == "parse_limit":
            raise _limit(None, "file", "工作簿超出解析预算") from None
        raise EvaluationImportError(
            [ImportIssue(None, "file", "工作簿结构无效")]
        ) from None
    except csv.Error as exc:
        if str(exc).startswith("field larger than field limit"):
            raise _limit(None, "file", "CSV 字段超出解析上限") from None
        raise EvaluationImportError(
            [ImportIssue(None, "file", "CSV 格式无效")]
        ) from None
    except (
        UnicodeError,
        BadZipFile,
        InvalidFileException,
        ParseError,
        OSError,
        KeyError,
        ValueError,
        IndexError,
        TypeError,
    ):
        raise EvaluationImportError(
            [ImportIssue(None, "file", "文件格式无效或不可读取")]
        ) from None
