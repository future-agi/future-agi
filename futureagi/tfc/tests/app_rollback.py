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


def detach_apps(state: ProjectState | None) -> ProjectState | None:
    """Drop cached ``StateApps`` from ``state`` so the next ``.apps`` renders fresh.

    Django's ``MigrationExecutor._migrate_all_forwards`` renders ``state.apps``
    before applying each migration and mutates it in place via
    ``StateApps.reload_models``. Complex migrations can leave FK
    ``related_model`` pointers referencing a pre-reload model class, so clearing
    ``apps`` guarantees a fresh, consistent registry (matching
    ``executor.loader.project_state(targets).apps``) without replaying the full
    migration graph.
    """
    if state is not None:
        state.__dict__.pop("apps", None)
    return state


def migrate_from_state(
    executor: MigrationExecutor,
    targets: list[tuple[str, str]],
    state: ProjectState | None,
) -> ProjectState:
    """Apply ``targets`` from ``state`` and detach incremental ``StateApps``."""
    result = executor.migrate(targets, state=detach_apps(state))
    result.__dict__.pop("apps", None)
    return result
