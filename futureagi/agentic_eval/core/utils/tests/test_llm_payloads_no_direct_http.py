"""Unused custom-prompt file processors and direct HTTP payload fetchers stay absent."""

import ast
import importlib.util
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import requests

from agentic_eval.core.utils import llm_payloads

BACKEND_ROOT = Path(__file__).resolve().parents[4]


def _module_exists(dotted_name: str) -> bool:
    try:
        return importlib.util.find_spec(dotted_name) is not None
    except ModuleNotFoundError:
        return False


def test_unused_custom_prompt_file_processor_copies_are_removed():
    oss_rel = (
        "agentic_eval/core_evals/fi_evals/llm/"
        "custom_prompt_evaluator/file_processor.py"
    )
    ee_rel = "ee/evals/llm/custom_prompt_evaluator/file_processor.py"

    assert not (BACKEND_ROOT / oss_rel).exists()
    assert not (BACKEND_ROOT / ee_rel).exists()
    assert not _module_exists(
        "agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.file_processor"
    )
    assert not _module_exists("ee.evals.llm.custom_prompt_evaluator.file_processor")


def test_unused_build_file_reference_content_helper_is_removed():
    assert not hasattr(llm_payloads, "build_file_reference_content")


def test_build_pdf_content_bedrock_url_does_not_fetch_over_http(monkeypatch):
    requests_get = Mock(side_effect=AssertionError("unexpected requests.get call"))
    urlopen_mock = Mock(side_effect=AssertionError("unexpected urlopen call"))
    monkeypatch.setattr(requests, "get", requests_get)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen_mock)

    url = "https://example.com/report.pdf"
    block = llm_payloads.build_pdf_content(
        provider="aws_bedrock_anthropic",
        file_id=url,
    )

    assert block == {
        "type": "file",
        "file": {"file_id": url, "format": "application/pdf"},
    }
    requests_get.assert_not_called()
    urlopen_mock.assert_not_called()

    inline = llm_payloads.build_pdf_content(
        provider="aws_bedrock_anthropic",
        pdf_input=b"%PDF-1.4\n",
        filename="x.pdf",
    )
    assert inline["type"] == "file"
    assert inline["file"]["filename"] == "x.pdf"
    assert inline["file"]["file_data"].startswith("data:application/pdf;base64,")


def test_llm_payloads_has_no_direct_requests_or_urlopen_imports():
    source_path = Path(llm_payloads.__file__).resolve()
    tree = ast.parse(source_path.read_text(encoding="utf-8"))

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)

    assert "requests" not in imported
    assert "urllib.request" not in imported
    assert "urllib.request.urlopen" not in imported
