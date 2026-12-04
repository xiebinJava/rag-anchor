"""Read multi-source evaluation cases through the supported spreadsheet format."""

import pytest

from rag_anchor.evaluation.dataset_import import EvaluationImportError, parse_dataset

HEADERS = "题号,问题,参考答案,预期文档,原文依据,是否应无答案,预期文档2,原文依据2"


def test_import_requires_both_halves_of_an_additional_evidence_pair() -> None:
    parsed = parse_dataset(
        "cases.csv",
        (
            HEADERS + "\n"
            "Q1,哪两个部门审批？,两个部门都审批,手册甲,甲部审批,否,手册乙,乙部审批\n"
            "Q2,这要多久？,两天,手册甲,处理时间为两天,否,手册乙,\n"
            "Q3,有没有优惠？,,,,是,手册乙,优惠\n"
        ).encode(),
        max_cases=10,
    )

    assert [case.case_id for case in parsed.cases] == ["Q1"]
    added = parsed.cases[0].additional_evidence
    assert [(item.expected_document, item.evidence_anchor) for item in added] == [
        ("手册乙", "乙部审批")
    ]
    assert {(issue.row, issue.field) for issue in parsed.issues} == {
        (3, "evidence_anchor_2"),
        (4, "expected_document_2"),
        (4, "evidence_anchor_2"),
    }


def test_excel_keeps_an_additional_required_document_as_a_pair() -> None:
    from io import BytesIO

    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.append(HEADERS.split(",") + ["等价原文2"])
    sheet.append(
        [
            "X1",
            "谁复核报告？",
            "甲与乙",
            "手册甲",
            "甲部复核",
            False,
            "手册乙",
            "乙部复核",
            "二部复核\n复核由乙部完成",
        ]
    )
    data = BytesIO()
    workbook.save(data)
    parsed = parse_dataset("cases.xlsx", data.getvalue(), max_cases=10)
    assert not parsed.issues
    assert [rule.expected_document for rule in parsed.cases[0].requirements()] == [
        "手册甲",
        "手册乙",
    ]
    assert parsed.cases[0].additional_evidence[0].equivalent_anchors == (
        "二部复核",
        "复核由乙部完成",
    )


def test_import_rejects_evidence_columns_beyond_the_supported_limit() -> None:
    with pytest.raises(EvaluationImportError) as exc:
        parse_dataset(
            "cases.csv",
            (
                HEADERS + ",预期文档6,evidence_anchor_6\n"
                "Q1,如何审批？,由甲审批,手册甲,甲部审批,否,,,,\n"
            ).encode(),
            max_cases=10,
        )
    assert [(issue.row, issue.field) for issue in exc.value.issues] == [
        (1, "预期文档6"),
        (1, "evidence_anchor_6"),
    ]


def test_equivalent_anchors_are_optional_alternatives_for_each_group() -> None:
    parsed = parse_dataset(
        "cases.csv",
        (
            HEADERS + ",等价原文,等价原文2\n"
            "Q1,哪里审批？,甲与乙,甲册,甲部审批,否,乙册,乙部审批,"
            '"由甲部审批\n请向甲部申请","由乙部审批\n请向乙部申请"\n'
            "Q2,如何联系？,,,,是,,,,\n"
        ).encode(),
        max_cases=10,
    )
    assert not parsed.issues
    assert [rule.equivalent_anchors for rule in parsed.cases[0].requirements()] == [
        ("由甲部审批", "请向甲部申请"),
        ("由乙部审批", "请向乙部申请"),
    ]
    assert parsed.cases[1].equivalent_anchors == ()


def test_equivalent_anchors_reject_orphans_duplicates_and_unbounded_lists() -> None:
    parsed = parse_dataset(
        "cases.csv",
        (
            HEADERS + ",等价原文,等价原文2\n"
            "Q1,有没有优惠？,,,,是,,,优惠,\n"
            "Q2,谁审批？,甲,甲册,甲部审批,否,,,,联系乙部\n"
            "Q3,谁审批？,甲,甲册,甲部审批,否,,,甲部审批,\n"
            "Q4,谁审批？,甲,甲册,甲部审批,否,甲册,另有审批,另有审批,\n"
            'Q5,谁审批？,甲,甲册,甲部审批,否,,,"一\n二\n三\n四\n五",\n'
        ).encode(),
        max_cases=10,
    )
    assert not parsed.cases
    assert {(issue.row, issue.field) for issue in parsed.issues} == {
        (2, "equivalent_anchors"),
        (3, "equivalent_anchors_2"),
        (4, "equivalent_anchors"),
        (5, "equivalent_anchors"),
        (6, "equivalent_anchors"),
    }
