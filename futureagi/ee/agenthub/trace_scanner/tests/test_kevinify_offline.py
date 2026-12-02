"""The scanner tests run without network access to NLTK data (see conftest)."""

import nltk

from ee.agenthub.trace_scanner.compress import kevinify, recover_verbatim


def test_kevinify_never_downloads_nltk_data(monkeypatch):
    downloads = []
    monkeypatch.setattr(nltk, "download", lambda *a, **k: downloads.append(a))

    raw = "Please note the user asked about billing."
    assert kevinify(raw) == "user asked billing"
    assert recover_verbatim("user asked billing", raw) == raw
    assert downloads == []
