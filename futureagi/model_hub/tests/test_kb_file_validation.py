"""Which PDF and DOCX uploads a knowledge base accepts, and the reason it gives."""

import io

import docx
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from model_hub.constants import MAX_KB_PDF_PAGES_CHECKED
from model_hub.services.document_text import extract_document_text
from model_hub.views.develop_dataset import CreateKnowledgeBaseView

EMPTY_PDF = {"status": False, "error": "File is empty or corrupted"}
CORRUPT_PDF = {"status": False, "error": "Invalid or corrupted PDF file"}
LOCKED = {"status": False, "error": "File is password-protected"}
EMPTY_DOCX = {"status": False, "error": "DOCX file is empty or corrupted"}


def _pdf(*pages, user_password=None):
    """A PDF with one page per item: its text, or None for a page without text."""
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=300, height=300)
        if text is None:
            continue
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 20 200 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    if user_password is not None:
        writer.encrypt(user_password, owner_password="owner", algorithm="AES-256")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _docx(*paragraphs, table=False):
    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        document.add_table(rows=1, cols=1)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def _check(name, content):
    upload = io.BytesIO(content)
    upload.name = name
    return CreateKnowledgeBaseView().is_file_readable(upload)


@pytest.mark.parametrize(
    "pages",
    [
        ("text",),
        (None, "text"),
        (None,) * (MAX_KB_PDF_PAGES_CHECKED - 1) + ("text",),
        # Past the checked pages nothing is known, so the indexer decides.
        (None,) * MAX_KB_PDF_PAGES_CHECKED + ("text",),
    ],
    ids=["first-page", "second-page", "last-checked-page", "after-checked-pages"],
)
def test_pdf_with_text_on_any_page_is_accepted(pages):
    content = _pdf(*pages)

    assert _check("report.pdf", content) == {"status": True}
    assert extract_document_text(content, "report.pdf") == "text"


@pytest.mark.parametrize("pages", [(), (None,), (None,) * MAX_KB_PDF_PAGES_CHECKED])
def test_pdf_without_any_text_is_refused_as_empty(pages):
    assert _check("empty.pdf", _pdf(*pages)) == EMPTY_PDF


def test_pdf_that_needs_a_password_is_refused_as_protected():
    assert _check("locked.pdf", _pdf("text", user_password="secret")) == LOCKED


def test_pdf_that_opens_without_a_password_is_accepted():
    """Only an owner password is set: any reader opens the file."""
    content = _pdf(None, "text", user_password="")

    assert PdfReader(io.BytesIO(content)).is_encrypted
    assert _check("print-locked.pdf", content) == {"status": True}


@pytest.mark.parametrize("content", [b"", b"not a pdf", b"%PDF-1.7\ncut off"])
def test_corrupt_pdf_is_refused(content):
    assert _check("broken.pdf", content) == CORRUPT_PDF


@pytest.mark.parametrize("blank", [0, 5, 200])
def test_docx_with_leading_blank_paragraphs_is_accepted(blank):
    content = _docx(*[" "] * blank, "text")
    assert _check("report.docx", content) == {"status": True}


def test_docx_with_only_a_table_is_accepted():
    assert _check("table.docx", _docx(table=True)) == {"status": True}


@pytest.mark.parametrize("paragraphs", [(), ("",) * 6])
def test_docx_without_content_is_refused_as_empty(paragraphs):
    assert _check("empty.docx", _docx(*paragraphs)) == EMPTY_DOCX


def test_corrupt_docx_is_refused():
    assert _check("broken.docx", b"not a docx") == {
        "status": False,
        "error": "Invalid DOCX file",
    }
