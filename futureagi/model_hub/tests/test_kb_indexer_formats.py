"""Tests for OME-1977: KBIndexer supports PDF, DOCX, TXT, MD, RTF and rejects unlisted formats cleanly."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from model_hub.services import document_text
from model_hub.utils.kb_indexer import KBIndexer


def _make_indexer() -> KBIndexer:
    indexer = KBIndexer.__new__(KBIndexer)
    indexer.chunks = []
    indexer.embedding_manager = MagicMock()
    indexer.process_content = MagicMock()
    return indexer


def test_document_text_extracts_markdown():
    md = b"# Knowledge Base\n\nMarkdown content with **bold** text."
    extracted = document_text.extract_document_text(md, "guide.md")
    assert "Knowledge Base" in extracted
    assert "Markdown content" in extracted


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("sample.txt", b"Plain text document content."),
        ("sample.md", b"# Heading\n\nMarkdown document content."),
        ("UPPER.MD", b"# Uppercase extension markdown."),
        ("sample.rtf", b"{\\rtf1\\ansi RTF document content.}"),
    ],
)
def test_process_file_indexes_text_md_and_rtf(
    tmp_path: Path, filename: str, content: bytes
):
    path = tmp_path / filename
    path.write_bytes(content)

    indexer = _make_indexer()
    indexer.process_file(str(path), "file-1", "kb-1", "org-1")

    indexer.process_content.assert_called_once()
    extracted_text = indexer.process_content.call_args.args[0]
    assert extracted_text.strip()


def test_process_file_indexes_docx(tmp_path: Path):
    import docx

    doc = docx.Document()
    doc.add_paragraph("DOCX knowledge base paragraph.")
    path = tmp_path / "sample.docx"
    doc.save(str(path))

    indexer = _make_indexer()
    indexer.process_file(str(path), "file-docx", "kb-1", "org-1")

    indexer.process_content.assert_called_once()
    assert "DOCX knowledge base paragraph." in indexer.process_content.call_args.args[0]


def test_process_file_indexes_pdf(tmp_path: Path, monkeypatch):
    path = tmp_path / "sample.pdf"
    path.write_bytes(b"%PDF-1.4 mock")

    indexer = _make_indexer()
    monkeypatch.setattr(indexer, "process_pdf", lambda p: "Extracted PDF content")
    indexer.process_file(str(path), "file-pdf", "kb-1", "org-1")

    indexer.process_content.assert_called_once_with(
        "Extracted PDF content", "file-pdf", "kb-1", "org-1"
    )


def test_process_file_rejects_unlisted_format_with_value_error(tmp_path: Path):
    """Unlisted formats raise ValueError naming supported formats, never UnboundLocalError."""
    path = tmp_path / "table.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")

    indexer = _make_indexer()
    with pytest.raises(ValueError, match="Unsupported file format"):
        indexer.process_file(str(path), "file-csv", "kb-1", "org-1")

    indexer.process_content.assert_not_called()


def test_is_file_readable_accepts_md_and_rejects_csv():
    from model_hub.views.develop_dataset import CreateKnowledgeBaseView

    view = CreateKnowledgeBaseView()

    md_file = io.BytesIO(b"# Markdown file\n\nHello world")
    md_file.name = "readme.md"
    assert view.is_file_readable(md_file) == {"status": True}

    csv_file = io.BytesIO(b"col1,col2\n1,2\n")
    csv_file.name = "data.csv"
    res = view.is_file_readable(csv_file)
    assert res["status"] is False
    for fmt in ("PDF", "DOCX", "TXT", "MD", "RTF"):
        assert fmt in res["error"]
