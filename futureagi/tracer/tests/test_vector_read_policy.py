"""Contracts of the vector workflows: one TrajectDB client, no ClickHouse forms."""

import re
from pathlib import Path

import pytest

_TRACER = Path(__file__).resolve().parents[1]
_QUERIES = _TRACER / "queries"
_VECTOR_MODULES = [
    _QUERIES / "error_analysis.py",
    _QUERIES / "error_clustering.py",
    _QUERIES / "eval_clustering.py",
    _QUERIES / "scan_baseline.py",
    _QUERIES / "scan_clustering.py",
    _TRACER / "services" / "embedding_projection.py",
    _TRACER / "services" / "grouping" / "feature_store.py",
    _TRACER / "services" / "grouping" / "lsh_narrowing.py",
    _TRACER / "services" / "trajectdb" / "clustering_tables.py",
]
# Forms that TrajectDB refuses, or accepts with another meaning.
_CLICKHOUSE_ONLY = re.compile(
    r"LIMIT\s+1\s+BY|\bargMax\s*\(|ALTER\s+TABLE|\bcityHash64\s*\(|\brand\s*\(\)"
    r"|\bhas(?:Any|All)?\s*\(|metadata\.(?:key|value)|has_issues = (?:true|false)"
    r"|\bWITH\s*\(|\binf\s*,"
)


@pytest.mark.parametrize("path", _VECTOR_MODULES, ids=lambda path: path.stem)
def test_vector_modules_only_use_trajectdb(path):
    source = path.read_text()
    assert "ClickHouseVectorDB" not in source
    assert "ch_vector" not in source
    assert "clickhouse.clustering_tables" not in source
    assert "clickhouse.client" not in source
    # Prose may name a form to say why it is not used.
    code = re.sub(r"``.*?``", "", source, flags=re.S)
    assert _CLICKHOUSE_ONLY.findall(code) == []


@pytest.mark.parametrize(
    ("module_name", "bounded_read_count"),
    [
        ("error_analysis.py", 1),
        ("error_clustering.py", 3),
        ("eval_clustering.py", 2),
        ("scan_baseline.py", 2),
        ("scan_clustering.py", 6),
    ],
)
def test_clustering_selects_use_the_bounded_read(module_name, bounded_read_count):
    source = (_QUERIES / module_name).read_text()

    assert len(re.findall(r"\bread_rows\(\s", source)) == bounded_read_count
    # The one read that needs the column names has the same limit.
    direct = source.count("client.query(")
    assert direct == source.count("timeout_seconds=clustering_tables.VECTOR_READ")


@pytest.mark.parametrize("path", _VECTOR_MODULES, ids=lambda path: path.stem)
def test_nearest_reads_put_missing_distances_last(path):
    """Where TrajectDB sorts NULL depends on the shape of the query."""
    source = path.read_text()
    assert source.count("ORDER BY distance ASC") == source.count(
        "ORDER BY distance ASC NULLS LAST"
    )
