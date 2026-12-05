"""Keep the collector's embedded suffix list in sync with the Python package."""

from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path

import pytest


def test_collector_tld_snapshot_matches_tldextract():
    if find_spec("tldextract") is None:
        pytest.skip("tldextract is not installed; its suffix snapshot is unavailable")

    repo_root = Path(__file__).resolve().parents[3]
    collector = repo_root / (
        "fi-collector/pkg/piiscrub/recognize/suffixlist/tld_set_snapshot.dat"
    )
    packaged = files("tldextract").joinpath(".tld_set_snapshot")
    if collector.read_bytes() != packaged.read_bytes():
        pytest.fail("collector suffix snapshot differs from tldextract's snapshot")
