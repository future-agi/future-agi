"""Regression coverage for project-scoped queue identity at rollout/read time."""

from unittest.mock import patch

import pytest
from django.db import connection

from model_hub.models.annotation_queues import QueueItem
from model_hub.tests.test_score_source_project_pin import (
    SPAN_ID,
    _legacy_queue_item,
    _queues_for_drawer,
)
from model_hub.tests.test_score_source_project_pin import (
    replayed_span as replayed_span,  # noqa: F401
)


@pytest.mark.django_db
def test_scoped_and_unknown_identity_indexes_also_emit_sql_on_pg14():
    # PostgreSQL 14 lacks NULLS NOT DISTINCT. Django silently skips an
    # entire UniqueConstraint that asks for it, even for non-NULL projects.
    with patch.object(
        type(connection.features),
        "supports_nulls_distinct_unique_constraints",
        False,
    ):
        with connection.schema_editor(collect_sql=True, atomic=False) as editor:
            for field in ("trace", "observation_span", "trace_session"):
                constraints = [
                    c for c in QueueItem._meta.constraints if field in c.fields
                ]
                assert any(
                    "project" in c.fields and c.create_sql(QueueItem, editor)
                    for c in constraints
                )
                assert any(
                    "project" not in c.fields and c.create_sql(QueueItem, editor)
                    for c in constraints
                )


@pytest.mark.django_db
def test_pinned_drawer_prefers_the_exact_item_over_an_earlier_unresolved_item(
    user,
    auth_client,
    replayed_span,  # noqa: F811
):
    old = _legacy_queue_item(user, replayed_span, "observation_span")
    item = QueueItem.objects.create(
        queue=old.queue,
        organization=user.organization,
        workspace=replayed_span.older.workspace,
        source_type="observation_span",
        observation_span_id=SPAN_ID,
        project=replayed_span.older,
        order=old.order + 1,
    )
    entries = _queues_for_drawer(
        auth_client, replayed_span, project_id=str(replayed_span.older.pk)
    )
    (entry,) = [e for e in entries if e["queue"]["id"] == str(old.queue_id)]
    assert entry["item"]["id"] == str(item.id)
