"""Smoke test for the dual-write seeder.

Asserts the 25-span corpus lands in both Postgres (ORM) and TrajectDB (SQL).
"""

import pytest

from tracer.models.observation_span import ObservationSpan
from tracer.services.trajectdb.client import get_trajectdb_client


@pytest.mark.django_db
def test_seeded_corpus_lands_in_both_stores(seeded_corpus):
    """Sanity: the module-scoped seed wrote the same row set to both stores."""
    project = seeded_corpus.project
    expected = seeded_corpus.counts["span_count"]
    assert ObservationSpan.objects.filter(project=project).count() == expected
    (stored,) = (
        get_trajectdb_client()
        .query(
            "SELECT count() FROM spans "
            "WHERE project_id = {project_id:String} AND is_deleted = 0",
            {"project_id": str(project.id)},
        )
        .rows
    )
    assert int(stored[0]) == expected
