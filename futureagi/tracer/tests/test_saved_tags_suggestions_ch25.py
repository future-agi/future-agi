"""Saved tags in tag suggestions and shared trace links.

A private ClickHouse database gets the complete v2 schema, so the suggestion
selector and the shared-link overlay run against real tables.
"""

import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.trajectdb.writers.tags import write_saved_tags

pytestmark = pytest.mark.django_db

# The clock the tests read against is taken per test (the autouse fixture
# below), never at import: a shard imports this file minutes before it runs it,
# and the saved tags are stamped with the clock at the moment of the write.
NOW = datetime.now(UTC)
START = NOW - timedelta(hours=1)
IMPORTED_NOW = NOW


@pytest.fixture(autouse=True)
def _clock_for_this_test(monkeypatch):
    """NOW and START as of this test, not of the import."""
    now = datetime.now(UTC)
    monkeypatch.setattr(sys.modules[__name__], "NOW", now)
    monkeypatch.setattr(sys.modules[__name__], "START", now - timedelta(hours=1))


@pytest.fixture
def other_project(db, organization):
    return Project.objects.create(
        name="Other Project",
        organization=organization,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )


class _Analytics:
    """The query executor the readers take, backed by the private database."""

    def __init__(self, client):
        self.client = client

    def execute_ch_query(self, query, params=None, **_kwargs):
        result = self.client.query(query, parameters=params or {})
        return SimpleNamespace(data=list(result.named_results()))


def _save(project, entity_type, entity_id, tags):
    write_saved_tags(
        project_id=project.id,
        entity_type=entity_type,
        entity_id=entity_id,
        tags=tags,
        organization_id=project.organization_id,
    )


def test_the_clock_is_taken_per_test_not_at_import():
    # A shard runs this file minutes after importing it; the saved tags are
    # stamped at the write, so the read window must end after this test began.
    assert NOW > IMPORTED_NOW
    assert datetime.now(UTC) - NOW < timedelta(minutes=1)
