"""nearest_sql on a real TrajectDB: order, ties, self, view, digests, dedupe."""

import uuid

from tracer.services.trajectdb.tests.test_clustering_grouping_live import (  # noqa: F401
    _feature,
    _plane,
    _receipt,
    app,
    server,
    store,
)


def test_nearest_sql_ranks_exact_cosine_per_pending_view(store):  # noqa: F811
    names = ["seed", "near", "mid", "twin", "far", "outside", "other_view"]
    ids = {name: str(uuid.UUID(int=index + 1)) for index, name in enumerate(names)}
    rows = [
        _feature(ids["seed"], _plane(1, 0)),
        _feature(ids["near"], _plane(0.99, 0.14)),
        # A second ready feature of one occurrence keeps only its nearest distance.
        _feature(ids["near"], _plane(0.6, 0.8), version="v2"),
        _feature(ids["mid"], _plane(0.8, 0.6)),
        _feature(ids["twin"], _plane(0.8, 0.6)),
        _feature(ids["far"], _plane(0, 1)),
        # Identical to the seed, but not an eligible candidate digest.
        _feature(ids["outside"], _plane(1, 0)),
        _feature(ids["other_view"], _plane(1, 0), view="task"),
    ]
    store.store.write_and_verify(**store.scope, rows=rows)

    nearest = store.store.candidate_occurrences(
        **store.scope,
        pending=[_receipt(rows[0]), _receipt(rows[5])],
        candidates=[
            _receipt(row) for row in rows if row["occurrence_id"] != ids["outside"]
        ],
        limit=4,
    )

    # Self excluded, the twin tie broken by id, the outside row and the other
    # view never scored, and the duplicate occurrence ranked once at its
    # nearest feature: v1 for the seed, v2 for the far pending vector.
    assert nearest == {
        (ids["seed"], "semantics"): [ids[n] for n in ("near", "mid", "twin", "far")],
        (ids["far"], "semantics"): [ids[n] for n in ("near", "mid", "twin", "seed")],
    }
