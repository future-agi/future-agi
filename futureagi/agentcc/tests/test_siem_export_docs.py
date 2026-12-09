"""docs/gateway/siem-export.md explains the SIEM export switch."""

from pathlib import Path

DOC = Path(__file__).resolve().parents[3] / "docs" / "gateway" / "siem-export.md"


def _text():
    return DOC.read_text()


def test_doc_names_the_switch_and_default():
    text = _text()
    assert "AGENTCC_SIEM_EXPORT_ENABLED" in text
    assert "off" in text.lower()


def test_doc_says_where_the_console_shows_the_state():
    text = _text()
    assert "Settings" in text and "SIEM export" in text
    assert "mcp-status" in text and "siem_export" in text


def test_doc_says_a_restart_is_needed():
    assert "restart" in _text().lower()
