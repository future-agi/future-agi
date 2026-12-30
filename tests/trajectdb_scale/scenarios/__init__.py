"""The seven scale suites, by plan id."""

from __future__ import annotations

from importlib import import_module

SUITES = {
    "S-01": "s01_ingest",
    "S-02": "s02_queries",
    "S-03": "s03_vectors",
    "S-04": "s04_churn",
    "S-05": "s05_isolation",
    "S-06": "s06_erasure",
    "S-07": "s07_crash",
}


def load(suite: str):
    return import_module(f"scenarios.{SUITES[suite]}")
