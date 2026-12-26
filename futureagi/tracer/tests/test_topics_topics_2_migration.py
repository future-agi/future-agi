"""The Topics buildout migration (CONTRACT §2.1.5): it is in the graph after
the Topics models, and the models it covers need no further migration (the
autodetector finds no change for them against the migration state)."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.questioner import NonInteractiveMigrationQuestioner
from django.db.migrations.state import ProjectState

BUILDOUT_SUFFIX = "_topics_buildout"
COVERED = {
    "topicconfig",
    "topic",
    "topicreviewitem",
    "topicedit",
    "topicsessionfact",
    "topicassignment",
    "topiccentroid",
    "topicmaplayout",
    "topicmappoint",
    "useralertmonitor",
    "changemarker",
}


def _buildout(loader):
    names = [
        name
        for app, name in loader.disk_migrations
        if app == "tracer" and name.endswith(BUILDOUT_SUFFIX)
    ]
    assert len(names) == 1, names
    return ("tracer", names[0])


@pytest.mark.django_db
def test_the_buildout_follows_the_topics_models():
    loader = MigrationLoader(connection, ignore_no_migrations=True)
    node = _buildout(loader)
    ancestors = loader.graph.forwards_plan(node)
    assert ("tracer", "0156_topics_models") in ancestors


@pytest.mark.django_db
def test_the_new_tables_and_columns_are_in_the_migration_state():
    loader = MigrationLoader(connection, ignore_no_migrations=True)
    state = loader.project_state(_buildout(loader))
    for model in (
        "topicsessionfact",
        "topicassignment",
        "topiccentroid",
        "topicmaplayout",
        "topicmappoint",
    ):
        assert ("tracer", model) in state.models
    config = state.models[("tracer", "topicconfig")]
    for field in (
        "unit",
        "environment",
        "reading_model",
        "reading_mode",
        "credit_cap",
        "paused_reason",
        "embed_model",
        "enabled_at",
        "last_refit_at",
        "last_layout_at",
        "max_rereads",
    ):
        assert field in config.fields, field
    ops = dict(state.models[("tracer", "topicedit")].fields["op"].choices)
    assert {"unmerge", "reorder", "mark_handoff", "undo"} <= set(ops)
    kinds = dict(state.models[("tracer", "changemarker")].fields["kind"].choices)
    assert set(kinds) == {
        "release",
        "expected",
        "prompt",
        "model",
        "tool",
        "kb",
        "gateway",
        "eval",
        "traffic",
        "other",
    }
    metric_types = dict(
        state.models[("tracer", "useralertmonitor")].fields["metric_type"].choices
    )
    assert {"topic_measure", "topic_volume", "topic_new", "derived_metric"} <= set(
        metric_types
    )


@pytest.mark.django_db
def test_the_covered_models_need_no_new_migration():
    loader = MigrationLoader(connection, ignore_no_migrations=True)
    autodetector = MigrationAutodetector(
        loader.project_state(),
        ProjectState.from_apps(apps),
        NonInteractiveMigrationQuestioner(specified_apps={"tracer"}, dry_run=True),
    )
    changes = autodetector.changes(graph=loader.graph, trim_to_apps={"tracer"})
    pending = []
    for migration in changes.get("tracer", []):
        for operation in migration.operations:
            name = (
                getattr(operation, "model_name", None) or getattr(operation, "name", "")
            ).lower()
            if name in COVERED:
                pending.append(operation.describe())
    assert pending == []
