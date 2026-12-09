"""Every app's migrations end in exactly one leaf.

Two migrations that both depend on the same parent and have no child leave an
app with two leaves. ``migrate`` then refuses to run ("Conflicting migrations
detected") and a fresh install stops before the schema exists. This builds
Django's own migration graph from the files on disk, with no database, and
fails naming each app that has more than one leaf and the leaves it has.
"""

from __future__ import annotations

from collections import defaultdict

import pytest
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.loader import MigrationLoader

pytestmark = pytest.mark.unit


def _apps_with_several_leaves(graph: MigrationGraph) -> dict[str, list[str]]:
    leaves: dict[str, list[str]] = defaultdict(list)
    for app_label, name in graph.leaf_nodes():
        leaves[app_label].append(name)
    return {
        app_label: sorted(names)
        for app_label, names in sorted(leaves.items())
        if len(names) > 1
    }


def _describe(several: dict[str, list[str]]) -> str:
    return "; ".join(
        f"{app_label} has {len(names)} leaf migrations: {', '.join(names)}"
        for app_label, names in several.items()
    )


def test_every_app_has_one_leaf_migration():
    graph = MigrationLoader(None, ignore_no_migrations=True).graph
    assert graph.leaf_nodes(), "the migration graph has no migrations at all"

    several = _apps_with_several_leaves(graph)

    assert not several, _describe(several)


def test_two_migrations_on_one_parent_are_named_with_their_app():
    graph = MigrationGraph()
    for key in [
        ("alpha", "0001_initial"),
        ("alpha", "0002_second"),
        ("beta", "0001_initial"),
        ("beta", "0002_left"),
        ("beta", "0002_right"),
    ]:
        graph.add_node(key, None)
    graph.add_dependency(
        "alpha.0002", ("alpha", "0002_second"), ("alpha", "0001_initial")
    )
    graph.add_dependency("beta.0002l", ("beta", "0002_left"), ("beta", "0001_initial"))
    graph.add_dependency("beta.0002r", ("beta", "0002_right"), ("beta", "0001_initial"))

    several = _apps_with_several_leaves(graph)

    assert several == {"beta": ["0002_left", "0002_right"]}
    assert _describe(several) == "beta has 2 leaf migrations: 0002_left, 0002_right"
