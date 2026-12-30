"""Pure F6 ranking and exact-key TrajectDB read tests; no model or server calls.

``tracer/services/trajectdb/tests/test_clustering_grouping_live.py`` runs the
statements on a real TrajectDB.
"""

import hashlib
import math
import uuid
from types import SimpleNamespace

import pytest

from tracer.models.trace_grouping import TraceGroupingFeature
from tracer.services.grouping import context as grouping_context
from tracer.services.grouping.context import (
    _select_candidates_for_retrieval,
    rank_f6_occurrences,
)
from tracer.services.grouping.feature_store import (
    MAX_BUCKETS_PER_FEATURE,
    PENDING_PER_STATEMENT,
    GroupingFeatureStore,
    nearest_sql,
)
from tracer.services.grouping.lsh_narrowing import (
    LSH_EXACT_FALLBACK_THRESHOLD,
    MAX_LSH_CANDIDATES,
    expand_lsh_probe_keys,
    lsh_bucket_sql,
    lsh_narrowing_enabled,
    narrow_candidates_with_lsh,
)
from tracer.services.trajectdb.errors import TrajectDbQueryError


def _vector(x=1.0, y=0.0):
    return [x, y, *([0.0] * 382)]


def test_f6_top20_per_view_rrf60_after_self_pair_and_eligibility_filters():
    candidates = ["seed", *(f"c{i:02}" for i in range(25))]
    ranked = rank_f6_occurrences(
        nearest={("seed", view): candidates for view in ("semantics", "task")},
        eligible_ids=set(candidates) - {"c03"},
        blocked_pairs={("seed", "c00")},
    )
    expected = [f"c{i:02}" for i in range(1, 23) if i != 3][:20]
    assert [item[0] for item in ranked] == expected
    assert ranked[0][1] == pytest.approx(2 / 61)
    assert ranked[-1][1] == pytest.approx(2 / 80)


def test_f6_index_order_precedes_id_and_rrf_fuses_views():
    ranked = rank_f6_occurrences(
        nearest={("seed", "semantics"): ["b", "a"], ("seed", "task"): ["a", "b"]},
        eligible_ids={"a", "b"},
        blocked_pairs=set(),
    )
    assert ranked == [
        ("a", pytest.approx(1 / 61 + 1 / 62)),
        ("b", pytest.approx(1 / 61 + 1 / 62)),
    ]


class _ReadClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, sql, params):
        self.calls.append((sql, params))
        return SimpleNamespace(rows=self.rows)


def _receipt(occurrence_id, view="semantics"):
    return {
        "occurrence_id": str(occurrence_id),
        "view": view,
        "source_digest": "sha256:" + "a" * 64,
        "feature_digest": "b" * 64,
    }


def _row(receipt):
    return (
        receipt["occurrence_id"],
        receipt["view"],
        receipt["source_digest"],
        receipt["feature_digest"],
        _vector(),
        384,
        "all-MiniLM-L6-v2",
        None,
        "test-release",
    )


def test_exact_key_vector_batch_preserves_receipt_order_and_scope():
    receipts = [_receipt(uuid.uuid4()), _receipt(uuid.uuid4())]
    client = _ReadClient([_row(receipts[1]), _row(receipts[0])])
    org_id, project_id = uuid.uuid4(), uuid.uuid4()
    result = GroupingFeatureStore(client).read_vectors(
        organization_id=org_id, project_id=project_id, receipts=receipts
    )
    assert [row["occurrence_id"] for row in result] == [
        item["occurrence_id"] for item in receipts
    ]
    assert len(client.calls) == 1
    sql, params = client.calls[0]
    assert (
        "(occurrence_id, view, source_digest, feature_digest) IN %(identities)s" in sql
    )
    assert params["org"] == org_id and params["project"] == project_id
    assert params["limit"] == 3
    assert len(params["identities"]) == 2


@pytest.mark.parametrize("mode", ["missing", "duplicate", "wrong_source", "nonfinite"])
def test_exact_key_vector_batch_rejects_missing_ambiguous_or_corrupt_rows(mode):
    receipt = _receipt(uuid.uuid4())
    row = _row(receipt)
    rows = {
        "missing": [],
        "duplicate": [row, row],
        "wrong_source": [(*row[:2], "sha256:" + "c" * 64, *row[3:])],
        "nonfinite": [(*row[:4], _vector(float("nan")), *row[5:])],
    }[mode]
    client = _ReadClient(rows)
    with pytest.raises(RuntimeError, match="missing or ambiguous"):
        GroupingFeatureStore(client).read_vectors(
            organization_id=uuid.uuid4(), project_id=uuid.uuid4(), receipts=[receipt]
        )


@pytest.mark.parametrize("lost", [None, "vector", "bucket"])
def test_features_are_ready_only_when_both_tables_return_them(lost):
    occurrence_id = str(uuid.uuid4())
    row = {
        **_receipt(occurrence_id),
        "text_digest": "c" * 64,
        "model": "all-MiniLM-L6-v2",
        "serving_release": "test-release",
        "vector": _vector(),
        "index_buckets": [{"table": table, "signature": 0} for table in range(8)],
    }
    stored = {"f6_grouping_features": 1, "f6_grouping_buckets": MAX_BUCKETS_PER_FEATURE}
    if lost == "vector":
        stored["f6_grouping_features"] = 0
    if lost == "bucket":
        stored["f6_grouping_buckets"] -= 1
    inserted = {}

    class _WriteClient:
        def insert_rows(self, table, rows):
            inserted[table] = rows

        def query(self, sql, params):
            (table,) = (name for name in stored if name in sql)
            (identity,) = params["identities"]
            rows = [(*identity, stored[table])] if stored[table] else []
            return SimpleNamespace(rows=rows)

    scope = {"organization_id": uuid.uuid4(), "project_id": uuid.uuid4()}
    store = GroupingFeatureStore(_WriteClient())
    if lost:
        with pytest.raises(RuntimeError, match="not yet readable"):
            store.write_and_verify(**scope, rows=[row])
    else:
        store.write_and_verify(**scope, rows=[row])
    assert len(inserted["f6_grouping_features"]) == 1
    assert len(inserted["f6_grouping_buckets"]) == MAX_BUCKETS_PER_FEATURE


def _digest(name):
    return hashlib.sha256(name.encode()).hexdigest()


class _NearestClient:
    """Answers the store's two reads like TrajectDB: the pending vectors, then
    nearest_sql with, per pending id, the nearest distinct candidates first,
    ties by id, at most ``limit``."""

    def __init__(self, features, error=None):
        self.features = features
        self.error = error
        self.calls = []

    def query(self, sql, params):
        if "pending" in params:
            stored = [
                (digest, *self.features[digest])
                for digest in params["pending"]
                if digest in self.features
            ]
            return SimpleNamespace(rows=[(d, o, v) for d, o, _, v in stored])
        self.calls.append((sql, params))
        if self.error:
            raise self.error
        rows = []
        for index, pending_id in enumerate(params["pending_ids"], start=1):
            query = params[f"vector_{index}"]
            nearest = {}
            for digest in params["candidates"]:
                occurrence_id, _, vector = self.features[digest]
                if occurrence_id != pending_id:
                    distance = 1 - _cosine(query, vector)
                    nearest[occurrence_id] = min(
                        distance, nearest.get(occurrence_id, distance)
                    )
            ranked = sorted((d, o) for o, d in nearest.items())[: params["limit"]]
            rows.extend((pending_id, o, d) for d, o in ranked)
        return SimpleNamespace(rows=rows)


def _cosine(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True)) / (
        math.hypot(*a) * math.hypot(*b)
    )


def _features():
    angles = {"near": 0.1, "far": 1.0, "mid": 0.5, "other": 1.4, "edge": 0.7}
    features = {
        _digest("seed:semantics"): ("seed", "semantics", _vector()),
        _digest("seed:task"): ("seed", "task", _vector()),
    }
    for name, angle in angles.items():
        for view in ("semantics", "task"):
            vector = _vector(math.cos(angle), math.sin(angle))
            features[_digest(f"{name}:{view}")] = (name, view, vector)
    # A second ready feature of one occurrence must not take a second rank.
    features[_digest("near:semantics:v2")] = ("near", "semantics", _vector(0.9, 0.2))
    return features


def _receipts(features, names):
    return [
        {"view": view, "feature_digest": digest}
        for digest, (name, view, _) in features.items()
        if name in names
    ]


def test_nearest_candidates_are_one_statement_per_view_in_index_order():
    features = _features()
    client = _NearestClient(features)
    candidates = _receipts(features, {"near", "mid", "far", "other", "edge"})
    result = GroupingFeatureStore(client).candidate_occurrences(
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pending=_receipts(features, {"seed"}),
        candidates=candidates,
        limit=3,
    )
    assert result == {
        ("seed", "semantics"): ["near", "mid", "edge"],
        ("seed", "task"): ["near", "mid", "edge"],
    }
    assert [params["view"] for _, params in client.calls] == ["semantics", "task"]
    for sql, params in client.calls:
        assert sql == nearest_sql(1)
        assert params["limit"] == 3
        assert sorted(params["candidates"]) == sorted(
            row["feature_digest"] for row in candidates if row["view"] == params["view"]
        )


def test_nearest_candidates_split_many_pending_vectors():
    count = PENDING_PER_STATEMENT + 1
    features = {
        _digest(f"o{i:02}"): (
            f"o{i:02}",
            "semantics",
            _vector(math.cos(i / count), math.sin(i / count)),
        )
        for i in range(count)
    }
    receipts = _receipts(features, {name for name, _, _ in features.values()})
    client = _NearestClient(features)
    result = GroupingFeatureStore(client).candidate_occurrences(
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pending=receipts,
        candidates=receipts,
        limit=1,
    )
    assert [len(params["pending_ids"]) for _, params in client.calls] == [
        PENDING_PER_STATEMENT,
        1,
    ]
    assert [sql for sql, _ in client.calls] == [
        nearest_sql(PENDING_PER_STATEMENT),
        nearest_sql(1),
    ]
    assert len(result) == count
    assert result[("o00", "semantics")] == ["o01"]


def test_nearest_candidates_refuse_a_pending_feature_that_is_not_stored():
    features = _features()
    client = _NearestClient(features)
    with pytest.raises(RuntimeError, match="pending grouping vector is missing"):
        GroupingFeatureStore(client).candidate_occurrences(
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=[{"view": "semantics", "feature_digest": _digest("lost")}],
            candidates=_receipts(features, {"near"}),
            limit=3,
        )
    assert client.calls == []


def test_nearest_sql_has_no_form_that_trajectdb_reads_differently():
    sql = nearest_sql(3)
    assert "WITH (" not in sql  # a scalar CTE is a parse error
    assert "inf," not in sql  # NULL in TrajectDB
    # Two arrays in one ARRAY JOIN are a cross product.
    clauses = [line for line in sql.splitlines() if line.startswith("ARRAY JOIN")]
    assert clauses == [
        "ARRAY JOIN arrayZip({pending_ids:Array(String)}, ranked) AS pair",
        "ARRAY JOIN pair.2 AS nearest",
    ]


def test_nearest_candidates_skip_reads_without_candidates():
    features = _features()
    client = _NearestClient(features)
    assert (
        GroupingFeatureStore(client).candidate_occurrences(
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=_receipts(features, {"seed"}),
            candidates=[],
            limit=40,
        )
        == {}
    )
    assert client.calls == []


@pytest.mark.parametrize(
    "receipt",
    [
        {"view": "lexical", "feature_digest": "a" * 64},
        {"view": "task", "feature_digest": "x"},
    ],
)
def test_nearest_candidates_reject_unknown_view_or_digest(receipt):
    with pytest.raises(ValueError, match="invalid candidate feature receipt"):
        GroupingFeatureStore(_NearestClient({})).candidate_occurrences(
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=[receipt],
            candidates=[],
            limit=40,
        )


@pytest.mark.parametrize("distance", [None, float("nan"), -1, 1e308])
def test_nearest_candidates_reject_a_missing_distance(distance):
    class _Client(_NearestClient):
        def query(self, sql, params):
            if "pending" in params:
                return super().query(sql, params)
            return SimpleNamespace(rows=[("seed", "near", distance)])

    client = _Client({"a" * 64: ("seed", "semantics", _vector())})
    with pytest.raises(RuntimeError, match="distance is invalid"):
        GroupingFeatureStore(client).candidate_occurrences(
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=[{"view": "semantics", "feature_digest": "a" * 64}],
            candidates=[{"view": "semantics", "feature_digest": "b" * 64}],
            limit=40,
        )


def test_nearest_candidates_name_an_oversized_statement():
    client = _NearestClient(
        {"a" * 64: ("seed", "semantics", _vector())},
        error=TrajectDbQueryError("SQL query exceeds the limit", status=400, code=456),
    )
    with pytest.raises(RuntimeError, match="statement size limit"):
        GroupingFeatureStore(client).candidate_occurrences(
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=[{"view": "semantics", "feature_digest": "a" * 64}],
            candidates=[{"view": "semantics", "feature_digest": "b" * 64}],
            limit=40,
        )


def test_lsh_probe_expansion_generates_exact_and_1bit_hamming_neighbors():
    dict_buckets = [{"table": t, "signature": 0} for t in range(8)]
    expanded_from_dicts = expand_lsh_probe_keys("semantics", dict_buckets)
    # 8 tables * (1 exact + 8 1-bit flips) = 72 unique keys
    assert len(expanded_from_dicts) == 72
    assert "semantics:0:0" in expanded_from_dicts
    assert "semantics:0:1" in expanded_from_dicts
    assert "semantics:0:128" in expanded_from_dicts

    keys = [f"semantics:{t}:0" for t in range(8)]
    assert expand_lsh_probe_keys("semantics", keys) == expanded_from_dicts
    # Ignores malformed dict/string entries and mismatched string views
    assert (
        expand_lsh_probe_keys(
            "task",
            [
                *keys,
                "bad:key",
                123,
                {"table": 9, "signature": 0},
                {"table": 0, "signature": 300},
                {"table": True, "signature": 1},
            ],
        )
        == []
    )
    assert expand_lsh_probe_keys("lexical", dict_buckets) == []


def test_lsh_narrowing_is_off_by_default_and_preserves_exact_candidates(settings):
    assert settings.ERROR_FEED_GROUPING_LSH_NARROWING_ENABLED is False
    assert lsh_narrowing_enabled() is False

    seed_digest = _digest("seed:semantics")
    total_candidates = LSH_EXACT_FALLBACK_THRESHOLD + 25
    candidates = [
        {"view": "semantics", "feature_digest": _digest(f"exact:{i}")}
        for i in range(total_candidates)
    ]
    pending = [
        {
            "view": "semantics",
            "feature_digest": seed_digest,
            "bucket_keys": [{"table": t, "signature": 42} for t in range(8)],
        }
    ]

    class _NoQueryClient:
        def query(self, *args, **kwargs):
            raise AssertionError("LSH bucket query must not run while flag is off")

    client = _NoQueryClient()
    store = GroupingFeatureStore(client)
    assert (
        narrow_candidates_with_lsh(
            client=client,
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=pending,
            candidates=candidates,
            limit=40,
        )
        == candidates
    )
    assert (
        _select_candidates_for_retrieval(
            store=store,
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            pending=pending,
            candidates=candidates,
            limit=40,
        )
        == candidates
    )


def test_large_project_narrows_candidates_via_f6_grouping_buckets(settings):
    settings.ERROR_FEED_GROUPING_LSH_NARROWING_ENABLED = True
    seed_digest = _digest("seed:semantics")
    near_digest = _digest("near:semantics")
    mid_digest = _digest("mid:semantics")
    ineligible_digest = _digest("ineligible:semantics")
    total_candidates = LSH_EXACT_FALLBACK_THRESHOLD + 25
    candidates = [
        {"view": "semantics", "feature_digest": near_digest},
        {"view": "semantics", "feature_digest": mid_digest},
    ] + [
        {"view": "semantics", "feature_digest": _digest(f"bg:{i}")}
        for i in range(total_candidates - 2)
    ]

    class _BucketClient:
        def __init__(self):
            self.calls = []

        def query(self, sql, params):
            self.calls.append((sql, params))
            assert sql == lsh_bucket_sql()
            return SimpleNamespace(
                rows=[(near_digest, 8), (ineligible_digest, 8), (mid_digest, 5)]
            )

    client = _BucketClient()
    pending = [
        {
            "view": "semantics",
            "feature_digest": seed_digest,
            # Production TraceGroupingFeature.bucket_keys stores index_buckets dicts.
            "bucket_keys": [{"table": t, "signature": 42} for t in range(8)],
        }
    ]
    narrowed = narrow_candidates_with_lsh(
        client=client,
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pending=pending,
        candidates=candidates,
        limit=2,
    )
    assert [row["feature_digest"] for row in narrowed] == [near_digest, mid_digest]
    assert len(client.calls) == 1
    assert len(client.calls[0][1]["buckets"]) == 72
    assert "semantics:0:42" in client.calls[0][1]["buckets"]

    selected = _select_candidates_for_retrieval(
        store=GroupingFeatureStore(client),
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pending=pending,
        candidates=candidates,
        limit=2,
    )
    assert [row["feature_digest"] for row in selected] == [near_digest, mid_digest]
    assert len(client.calls) == 2


def test_huge_project_falls_back_to_full_candidates_when_bucket_hits_below_limit(
    settings,
):
    settings.ERROR_FEED_GROUPING_LSH_NARROWING_ENABLED = True
    seed_digest = _digest("seed:semantics")
    near_digest = _digest("near:semantics")
    candidates = [{"view": "semantics", "feature_digest": near_digest}] + [
        {"view": "semantics", "feature_digest": _digest(f"huge:{i}")}
        for i in range(MAX_LSH_CANDIDATES + 5)
    ]

    class _HugeClient:
        def __init__(self):
            self.calls = []

        def query(self, sql, params):
            self.calls.append((sql, params))
            assert sql == lsh_bucket_sql()
            return SimpleNamespace(rows=[(near_digest, 8)])

    client = _HugeClient()
    narrowed = narrow_candidates_with_lsh(
        client=client,
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pending=[
            {
                "view": "semantics",
                "feature_digest": seed_digest,
                "bucket_keys": [{"table": t, "signature": 7} for t in range(8)],
            }
        ],
        candidates=candidates,
        limit=40,
    )
    assert len(narrowed) == len(candidates)
    assert len(client.calls) == 1


def test_feature_receipt_dict_feeds_lsh_candidate_selection(settings):
    settings.ERROR_FEED_GROUPING_LSH_NARROWING_ENABLED = True
    finding_id = uuid.uuid4()
    seed_digest = _digest("seed:semantics")
    near_digest = _digest("near:semantics")
    mid_digest = _digest("mid:semantics")
    bucket_keys = [{"table": table, "signature": 42} for table in range(8)]
    feature_row = TraceGroupingFeature(
        finding_id=finding_id,
        view="semantics",
        source_digest="sha256:" + "a" * 64,
        evidence_revision="sha256:" + "b" * 64,
        text_digest="c" * 64,
        feature_digest=seed_digest,
        bucket_keys=bucket_keys,
    )
    pending_receipt = grouping_context._receipt(feature_row)
    assert pending_receipt == {
        "occurrence_id": str(finding_id),
        "view": "semantics",
        "source_digest": "sha256:" + "a" * 64,
        "evidence_revision": "sha256:" + "b" * 64,
        "text_digest": "c" * 64,
        "feature_digest": seed_digest,
        "bucket_keys": bucket_keys,
    }

    total_candidates = LSH_EXACT_FALLBACK_THRESHOLD + 25
    candidates = [
        {"view": "semantics", "feature_digest": near_digest},
        {"view": "semantics", "feature_digest": mid_digest},
    ] + [
        {"view": "semantics", "feature_digest": _digest(f"receipt-bg:{index}")}
        for index in range(total_candidates - 2)
    ]

    class _BucketClient:
        def __init__(self):
            self.calls = []

        def query(self, sql, params):
            self.calls.append((sql, params))
            assert sql == lsh_bucket_sql()
            return SimpleNamespace(rows=[(near_digest, 8), (mid_digest, 5)])

    client = _BucketClient()
    selected = _select_candidates_for_retrieval(
        store=GroupingFeatureStore(client),
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        pending=[pending_receipt],
        candidates=candidates,
        limit=2,
    )
    assert [row["feature_digest"] for row in selected] == [near_digest, mid_digest]
    assert len(client.calls) == 1
    assert "semantics:0:42" in client.calls[0][1]["buckets"]
