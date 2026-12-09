"""docs/gateway/alerts.md warns about use_tls off and explains SSL_CERT_FILE."""

from pathlib import Path

DOC = Path(__file__).resolve().parents[2] / "docs" / "gateway" / "alerts.md"


def _text():
    assert DOC.is_file(), "docs/gateway/alerts.md is missing"
    return DOC.read_text()


def test_use_tls_off_warns_credentials_in_plaintext():
    text = _text()
    assert "use_tls" in text
    lowered = text.lower()
    assert "plaintext" in lowered
    assert "username" in lowered and "password" in lowered


def test_ssl_cert_file_line_for_private_ca():
    text = _text()
    assert "SSL_CERT_FILE" in text
    assert "STARTTLS" in text
