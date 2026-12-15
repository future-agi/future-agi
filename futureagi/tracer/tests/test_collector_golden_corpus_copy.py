"""Keep the collector's copy of the PII golden corpus identical to the Python corpus.

The Go scrubber's golden test reads fi-collector/pkg/piiscrub/testdata/golden, a
byte-for-byte copy of tracer/tests/fixtures/pii_golden. Both scrubbers must be
tested against the same data, so any difference fails here.
"""

from pathlib import Path

import pytest

CORPUS_FILES = ("inputs.json", "expected.json")


@pytest.mark.parametrize("name", CORPUS_FILES)
def test_collector_golden_corpus_matches_python_corpus(name):
    repo_root = Path(__file__).resolve().parents[3]
    python_copy = repo_root / "futureagi/tracer/tests/fixtures/pii_golden" / name
    collector_copy = repo_root / "fi-collector/pkg/piiscrub/testdata/golden" / name
    if collector_copy.read_bytes() != python_copy.read_bytes():
        pytest.fail(
            f"collector golden corpus {name} differs from the Python corpus; "
            "copy the Python file over the collector's"
        )
