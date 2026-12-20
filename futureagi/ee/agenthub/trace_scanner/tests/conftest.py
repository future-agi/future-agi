"""Keep the trace scanner tests off the network.

kevinify() loads NLTK's English stopwords and punkt_tab through
tfc.utils.nltk_data.ensure_nltk_data, which downloads a missing resource at
run time unless NLTK_DOWNLOAD_MISSING is false. A CI checkout has no baked
NLTK data, so without this fixture these tests fetch it over the network.
"""

import pytest

from ee.agenthub.trace_scanner import compress
from tfc.utils.nltk_data import DOWNLOAD_ENV

# A small subset of NLTK's English stopword list; enough for these tests.
TEST_STOPWORDS = frozenset(
    {"a", "about", "an", "and", "are", "is", "of", "the", "them", "to", "was"}
)


@pytest.fixture(autouse=True)
def _offline_nltk_data(monkeypatch):
    # As in the images: a missing punkt_tab raises instead of downloading,
    # and kevinify falls back to str.split().
    monkeypatch.setenv(DOWNLOAD_ENV, "false")
    monkeypatch.setattr(
        compress, "_all_stops", lambda: TEST_STOPWORDS | compress._EXTRA_STOPS
    )
