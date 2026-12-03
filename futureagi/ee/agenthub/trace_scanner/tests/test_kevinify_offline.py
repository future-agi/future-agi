"""The scanner tests run without NLTK data and never download it (see conftest)."""

import nltk
import pytest

# Bound at import, before the conftest fixture swaps compress._all_stops for a
# fixed stopword set: this is the real, functools-cached loader.
from ee.agenthub.trace_scanner.compress import _all_stops, kevinify, recover_verbatim
from tfc.utils import nltk_data


@pytest.fixture
def no_nltk_data(monkeypatch):
    """No NLTK resource is installed or already checked; downloads are recorded."""
    monkeypatch.setattr(nltk_data, "_present", set())

    def find(path):
        raise LookupError(path)

    downloads = []

    def download(package, quiet=False, raise_on_error=False):
        downloads.append(package)
        return True

    monkeypatch.setattr(nltk.data, "find", find)
    monkeypatch.setattr(nltk, "download", download)
    return downloads


def test_kevinify_falls_back_to_split_without_downloading(no_nltk_data):
    # nltk.word_tokenize would give "ca" and "n't" here; str.split() keeps "can't".
    raw = "Please note the user can't pay."
    assert kevinify(raw) == "user can't pay"
    assert recover_verbatim("user can't pay", raw) == raw
    assert no_nltk_data == []


def test_missing_stopwords_raise_instead_of_downloading(no_nltk_data):
    # __wrapped__ bypasses the cache, so stopwords loaded by an earlier test in
    # the process cannot satisfy this check.
    with pytest.raises(LookupError, match="install_nltk_data.py"):
        _all_stops.__wrapped__()
    assert no_nltk_data == []
