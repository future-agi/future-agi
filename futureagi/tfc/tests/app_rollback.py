"""Roll one app back for a migration test without rolling back its dependents."""

from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState


def unapply_app_from(
    executor: MigrationExecutor, migration: tuple[str, str]
) -> ProjectState:
    """Unapply ``migration`` and every later migration of its app built on it.

    ``executor.migrate([parent])`` also unapplies each other app's migrations
    that depend on this range, and walks a rendered project state across all of
    them: minutes per test. Here the other apps stay applied, so none of them may
    point at a table or column the range drops (Postgres drops with CASCADE).
    The app's leaf is always in the range: ``executor.migrate(leaf_nodes)``
    re-applies all of it.

    Returns the post-unapply ``ProjectState`` so callers can inspect historical
    models via ``state.apps`` and pass ``state=state`` to subsequent forward
    ``executor.migrate(...)`` calls without rebuilding the full migration graph.
    """
    graph = executor.loader.graph
    applied = executor.loader.applied_migrations
    plan = [
        (graph.nodes[key], True)
        for key in graph.backwards_plan(migration)
        if key[0] == migration[0] and key in applied
    ]
    return executor.migrate([migration], plan=plan)
