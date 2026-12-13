"""Keep the collector's embedded suffix list in sync with the Python package."""

import importlib.metadata
from importlib.resources import files
from pathlib import Path

import pytest


def test_collector_tld_snapshot_matches_tldextract():
    assert importlib.metadata.version("tldextract") == "5.3.1"

    repo_root = Path(__file__).resolve().parents[3]
    collector = repo_root / (
        "fi-collector/pkg/piiscrub/recognize/suffixlist/tld_set_snapshot.dat"
    )
    packaged = files("tldextract").joinpath(".tld_set_snapshot")
    if collector.read_bytes() != packaged.read_bytes():
        pytest.fail("collector suffix snapshot differs from tldextract's snapshot")
