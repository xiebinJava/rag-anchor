from io import BytesIO

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from rag_anchor.config import get_settings
from rag_anchor.uploads import binary
from tests.integration.test_document_import import make_pdf


def test_pdf_read_reports_native_scanned_and_empty_pages() -> None:
    source = make_pdf("Native text", None, None, scanned=frozenset({2}))

    result = binary.read_pdf_in_subprocess(source, checkpoint=lambda: None)

    assert [(page.kind, page.text) for page in result.pages] == [
        ("text", "Native text"),
        ("scan", ""),
        ("empty", ""),
    ]
    assert result.candidate_pages == (2,)
    assert result.pages[0].width == 612
    assert result.pages[0].height == 792
    assert result.pages[0].rotation == 0
    assert not result.signed


def test_legacy_scan_keeps_ocr_required_error() -> None:
    source = make_pdf(None, scanned=frozenset({1}))
    spec = binary.BinaryInput(
        import_id="legacy",
        file_format="pdf",
        title="Scan",
        chunk_config=get_settings().chunk_config().to_json_dict(),
        size_bytes=len(source),
    )

    with pytest.raises(binary.BinaryParseError, match="ocr_required"):
        binary.parse_in_subprocess(spec, source, checkpoint=lambda: None)


@pytest.mark.parametrize("filled", [False, True])
def test_pdf_scan_reports_filled_signature_fields(filled: bool) -> None:
    writer = PdfWriter(clone_from=BytesIO(make_pdf(None, scanned=frozenset({1}))))
    signature = DictionaryObject(
        {
            NameObject("/FT"): NameObject("/Sig"),
            NameObject("/T"): TextStringObject("Seal"),
        }
    )
    if filled:
        signature[NameObject("/V")] = DictionaryObject(
            {NameObject("/Type"): NameObject("/Sig")}
        )
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject([signature])}
    )
    buffer = BytesIO()
    writer.write(buffer)
    result = binary.read_pdf_in_subprocess(buffer.getvalue(), checkpoint=lambda: None)
    assert result.signed is filled
    assert result.candidate_pages == (1,)


def test_pdf_scan_finds_an_image_inside_a_form_xobject() -> None:
    writer = PdfWriter(clone_from=BytesIO(make_pdf(None)))
    page = writer.pages[0]
    form = DecodedStreamObject()
    form[NameObject("/Subtype")] = NameObject("/Form")
    form.set_data(b"q BI /W 1 /H 1 /BPC 8 /CS /G ID \x00 EI Q")
    form_ref = writer._add_object(form)  # pyright: ignore[reportPrivateUsage]
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject({NameObject("/Scan"): form_ref}),
        }
    )
    content = DecodedStreamObject()
    content.set_data(b"q /Scan Do Q")
    page[NameObject("/Contents")] = writer._add_object(content)  # pyright: ignore[reportPrivateUsage]
    buffer = BytesIO()
    writer.write(buffer)
    result = binary.read_pdf_in_subprocess(buffer.getvalue(), checkpoint=lambda: None)
    assert result.candidate_pages == (1,)


@pytest.mark.parametrize("drawn", [False, True])
def test_pdf_image_resources_only_need_ocr_when_drawn(drawn: bool) -> None:
    writer = PdfWriter(clone_from=BytesIO(make_pdf("Native text", None)))
    page = writer.pages[1]
    image = DecodedStreamObject()
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/BitsPerComponent"): NumberObject(8),
            NameObject("/ColorSpace"): NameObject("/DeviceGray"),
        }
    )
    image.set_data(b"\x00")
    image_ref = writer._add_object(image)  # pyright: ignore[reportPrivateUsage]
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/XObject"): DictionaryObject({NameObject("/Scan"): image_ref})}
    )
    if drawn:
        contents = DecodedStreamObject()
        contents.set_data(b"q /Scan Do Q")
        page[NameObject("/Contents")] = writer._add_object(contents)  # pyright: ignore[reportPrivateUsage]
    else:
        del page[NameObject("/Contents")]
    buffer = BytesIO()
    writer.write(buffer)

    result = binary.read_pdf_in_subprocess(buffer.getvalue(), checkpoint=lambda: None)

    assert [page.kind for page in result.pages] == [
        "text",
        "scan" if drawn else "empty",
    ]
    assert result.candidate_pages == ((2,) if drawn else ())


def test_native_pdf_with_many_form_fields_does_not_need_a_signature_scan() -> None:
    writer = PdfWriter(clone_from=BytesIO(make_pdf("Native text")))
    fields = ArrayObject()
    for number in range(2049):
        field = DictionaryObject(
            {
                NameObject("/FT"): NameObject("/Tx"),
                NameObject("/T"): TextStringObject(f"Field {number}"),
            }
        )
        fields.append(writer._add_object(field))  # pyright: ignore[reportPrivateUsage]
    writer.root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): fields}
    )
    buffer = BytesIO()
    writer.write(buffer)

    result = binary.read_pdf_in_subprocess(buffer.getvalue(), checkpoint=lambda: None)

    assert result.candidate_pages == ()
    assert result.pages[0].text == "Native text"
