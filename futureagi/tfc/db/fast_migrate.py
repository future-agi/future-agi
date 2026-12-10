"""Scoped ProjectState model reloading for forward Django migrations.

Django's ``ProjectState._find_reload_model`` reloads every model directly
related to the target model's foreign-key targets even when ``delay=True``.
In a schema where central tables (such as ``Organization`` or ``Project``)
have over a hundred incoming foreign keys, a single ``AddIndex``,
``AddConstraint``, ``AddField``, or ``AlterField`` re-renders ~130–400
models inside ``StateApps``. Across ~880 migrations that quadratic work
dominates cold ``migrate`` wall time.

This module installs a fail-open optimization scoped strictly to forward
``Migration.apply`` execution on Django 5.1:

- For provably single-model operations (creating a plain concrete model,
  adding/removing/altering non-PK/non-M2M/unreferenced fields, and
  index/constraint/option operations on concrete models without subclasses
  or proxies), ``_find_reload_model`` reloads only the single target model
  (plus any auto-created M2M through models already registered on it) and
  marks ``project_state.is_delayed = True``.
- Before any operation outside that allowlist (``RunPython``,
  ``DeleteModel``, ``RenameModel``, ``AlterModelTable``, ``RenameField``,
  ``SeparateDatabaseAndState``, M2M/proxy/inheritance changes, PK or
  referenced-unique changes, or any custom operation subclass), any delayed
  ``StateApps`` cache is flushed before ``project_state.clone()`` so both
  ``old_state`` and ``project_state`` render a fresh, consistent registry.
- At the end of ``MigrationExecutor.migrate()``, any remaining delayed
  ``StateApps`` cache is cleared so callers receive a consistent state.
- ``Migration.unapply()``, ``makemigrations``, ``MigrationAutodetector``,
  and direct ``ProjectState`` callers keep stock Django behavior.

Set ``FI_FAST_MIGRATE=0`` (or ``false``/``off``/``no``) to disable.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import django
from django.contrib.postgres.operations import (
    AddIndexConcurrently,
    RemoveIndexConcurrently,
)
from django.db import models
from django.db.migrations import utils as migration_utils
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.migration import Migration
from django.db.migrations.operations.base import Operation
from django.db.migrations.operations.fields import (
    AddField,
    AlterField,
    RemoveField,
)
from django.db.migrations.operations.models import (
    AddConstraint,
    AddIndex,
    AlterIndexTogether,
    AlterModelManagers,
    AlterModelOptions,
    AlterModelTableComment,
    AlterUniqueTogether,
    CreateModel,
    IndexOperation,
    ModelOperation,
    RemoveConstraint,
    RemoveIndex,
    RenameIndex,
)
from django.db.migrations.operations.special import RunPython, RunSQL
from django.db.migrations.state import ModelState, ProjectState
from django.db.models.fields.related import RECURSIVE_RELATIONSHIP_CONSTANT
from django.db.transaction import atomic

logger = logging.getLogger(__name__)

ENV_VAR = "FI_FAST_MIGRATE"
SUPPORTED_DJANGO_MINOR: tuple[int, int] = (5, 1)
_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})
_DEFAULT_MODEL_BASES: tuple[type[models.Model] | str, ...] = (models.Model,)

_SINGLE_MODEL_METADATA_OPS: frozenset[type[Operation]] = frozenset(
    {
        AddIndex,
        AddIndexConcurrently,
        RemoveIndex,
        RemoveIndexConcurrently,
        RenameIndex,
        AddConstraint,
        RemoveConstraint,
        AlterUniqueTogether,
        AlterIndexTogether,
        AlterModelTableComment,
        AlterModelOptions,
        AlterModelManagers,
    }
)
_NOOP_DB_OPS: frozenset[type[Operation]] = frozenset(
    {
        AlterModelOptions,
        AlterModelManagers,
    }
)


@dataclass
class _HookState:
    installed: bool = False
    orig_apply: Any = None
    orig_find_reload_model: Any = None
    orig_executor_migrate: Any = None


_LOCK = threading.Lock()
_ACTIVE = threading.local()
_HOOKS = _HookState()


def _get_attr(target: Any, attr: str) -> Any:
    return getattr(target, attr)


def _patch_attr(target: Any, attr: str, value: Any) -> Any:
    original = getattr(target, attr)
    setattr(target, attr, value)
    return original


def _resolve_relation(
    model: Any,
    app_label: str | None = None,
    model_name: str | None = None,
) -> tuple[str, str]:
    fn: Any = _get_attr(migration_utils, "resolve_relation")
    resolved: tuple[str, str] = fn(model, app_label, model_name)
    return resolved


def _field_is_referenced(
    state: ProjectState,
    model_tuple: tuple[str, str],
    field_tuple: tuple[str, Any],
) -> bool:
    fn: Any = _get_attr(migration_utils, "field_is_referenced")
    return bool(fn(state, model_tuple, field_tuple))


def is_enabled() -> bool:
    """Return True unless ``FI_FAST_MIGRATE`` explicitly disables the fast path."""
    raw = os.environ.get(ENV_VAR, "1").strip().lower()
    return raw not in _DISABLED_VALUES


def is_installed() -> bool:
    """Return True when the migration hooks are currently installed."""
    return _HOOKS.installed


@contextmanager
def fast_migrate_disabled() -> Iterator[None]:
    """Temporarily bypass the fast path on the current thread."""
    previous = getattr(_ACTIVE, "disabled", False)
    _ACTIVE.disabled = True
    try:
        yield
    finally:
        _ACTIVE.disabled = previous


def _is_compatible_django() -> bool:
    if django.VERSION[:2] != SUPPORTED_DJANGO_MINOR:
        return False
    required: tuple[tuple[Any, str], ...] = (
        (Migration, "apply"),
        (MigrationExecutor, "migrate"),
        (ProjectState, "_find_reload_model"),
        (ProjectState, "clear_delayed_apps_cache"),
        (ProjectState, "clone"),
        (ProjectState, "reload_model"),
        (ProjectState, "_reload"),
        (migration_utils, "field_is_referenced"),
        (migration_utils, "resolve_relation"),
    )
    return all(hasattr(obj, attr) for obj, attr in required)


def _is_parent_link(field: Any) -> bool:
    remote_field = getattr(field, "remote_field", None)
    return bool(
        remote_field is not None and getattr(remote_field, "parent_link", False)
    )


def _model_m2m_targets_ready(
    state: ProjectState,
    app_label: str,
    model_key: tuple[str, str],
    model_state: ModelState,
) -> bool:
    for field in model_state.fields.values():
        if not getattr(field, "many_to_many", False):
            continue
        # Explicit through= M2Ms couple two ModelStates; reloading the declaring
        # model without the through model leaves m2m_field_name() stale until
        # flush, so fall back to stock Django.
        through = getattr(field.remote_field, "through", None)
        if through is not None and not getattr(
            getattr(through, "_meta", None), "auto_created", False
        ):
            return False
        if not _relation_target_ready(state, app_label, model_key, field):
            return False
    return True


def _has_dependent_subclasses_or_proxies(
    state: ProjectState,
    model_key: tuple[str, str],
) -> bool:
    for other_key, other_state in state.models.items():
        if other_key == model_key:
            continue
        bases = other_state.bases
        if bases == _DEFAULT_MODEL_BASES:
            continue
        for base in bases:
            if base is models.Model:
                continue
            if isinstance(base, str) or (
                isinstance(base, type) and issubclass(base, models.Model)
            ):
                if _resolve_relation(base, other_state.app_label) == model_key:
                    return True
    return False


def _relation_target_ready(
    state: ProjectState,
    app_label: str,
    self_key: tuple[str, str],
    field: Any,
) -> bool:
    if not getattr(field, "is_relation", False):
        return True
    remote_field = getattr(field, "remote_field", None)
    if remote_field is None:
        return False
    target = remote_field.model
    if target == RECURSIVE_RELATIONSHIP_CONSTANT:
        return True
    target_key = _resolve_relation(target, app_label)
    if target_key == self_key:
        return True
    if target_key not in state.models and target_key[0] not in state.real_apps:
        return False
    apps_obj: Any = state.__dict__.get("apps")
    if apps_obj is not None:
        app_models = apps_obj.all_models.get(target_key[0])
        if not app_models or target_key[1] not in app_models:
            return False
    return True


def _can_scope_existing_model(
    state: ProjectState,
    model_key: tuple[str, str],
) -> bool:
    if model_key[0] in state.real_apps:
        return False
    model_state: ModelState | None = state.models.get(model_key)
    if model_state is None:
        return False
    if model_state.options.get("proxy", False):
        return False
    if model_state.bases != _DEFAULT_MODEL_BASES:
        return False
    if not _model_m2m_targets_ready(state, model_key[0], model_key, model_state):
        return False
    if _has_dependent_subclasses_or_proxies(state, model_key):
        return False
    apps_obj: Any = state.__dict__.get("apps")
    if apps_obj is not None:
        app_models = apps_obj.all_models.get(model_key[0])
        if not app_models or model_key[1] not in app_models:
            return False
        if apps_obj._pending_operations.get(model_key):
            return False
    return True


def _scoped_reload_targets(
    app_label: str,
    operation: Operation,
    state: ProjectState,
) -> frozenset[tuple[str, str]] | None:
    """Return the exact model keys to reload for a safe single-model op, or None."""
    op_type = type(operation)

    if op_type in _SINGLE_MODEL_METADATA_OPS:
        if isinstance(operation, IndexOperation):
            model_key = (app_label, operation.model_name_lower)
        elif isinstance(operation, ModelOperation):
            model_key = (app_label, operation.name_lower)
        else:
            return None
        if _can_scope_existing_model(state, model_key):
            return frozenset({model_key})
        return None

    if op_type is CreateModel and isinstance(operation, CreateModel):
        model_key = (app_label, operation.name_lower)
        if app_label in state.real_apps or model_key in state.models:
            return None
        if operation.options.get("proxy", False):
            return None
        if operation.bases != _DEFAULT_MODEL_BASES:
            return None
        if _has_dependent_subclasses_or_proxies(state, model_key):
            return None
        apps_obj: Any = state.__dict__.get("apps")
        if apps_obj is not None and apps_obj._pending_operations.get(model_key):
            return None
        for _, field in operation.fields:
            if getattr(field, "many_to_many", False) or _is_parent_link(field):
                return None
            if not _relation_target_ready(state, app_label, model_key, field):
                return None
        return frozenset({model_key})

    if op_type is AddField and isinstance(operation, AddField):
        model_key = (app_label, operation.model_name_lower)
        if not _can_scope_existing_model(state, model_key):
            return None
        field = operation.field
        if (
            getattr(field, "many_to_many", False)
            or getattr(field, "primary_key", False)
            or _is_parent_link(field)
        ):
            return None
        if not _relation_target_ready(state, app_label, model_key, field):
            return None
        return frozenset({model_key})

    if op_type is RemoveField and isinstance(operation, RemoveField):
        model_key = (app_label, operation.model_name_lower)
        if not _can_scope_existing_model(state, model_key):
            return None
        old_field = state.models[model_key].fields.get(operation.name)
        if old_field is None:
            return None
        if (
            getattr(old_field, "many_to_many", False)
            or getattr(old_field, "primary_key", False)
            or _is_parent_link(old_field)
        ):
            return None
        if (
            getattr(old_field, "unique", False)
            or getattr(old_field, "is_relation", False)
        ) and _field_is_referenced(state, model_key, (operation.name, old_field)):
            return None
        return frozenset({model_key})

    if op_type is AlterField and isinstance(operation, AlterField):
        model_key = (app_label, operation.model_name_lower)
        if not _can_scope_existing_model(state, model_key):
            return None
        old_field = state.models[model_key].fields.get(operation.name)
        if old_field is None:
            return None
        new_field = operation.field
        if (
            getattr(old_field, "many_to_many", False)
            or getattr(new_field, "many_to_many", False)
            or getattr(old_field, "primary_key", False)
            or getattr(new_field, "primary_key", False)
            or _is_parent_link(old_field)
            or _is_parent_link(new_field)
        ):
            return None
        # BaseDatabaseSchemaEditor._alter_field only inspects incoming
        # relations (_related_non_m2m_objects) when altering a PK or when both
        # old and new fields are unique. Flush when both are unique and
        # referenced by another model. Non-unique, non-PK fields cannot be FK
        # targets (and field_is_referenced returns True for every field on any
        # M2M target model because M2M has to_fields=None).
        if (
            getattr(old_field, "unique", False)
            and getattr(new_field, "unique", False)
            and _field_is_referenced(state, model_key, (operation.name, old_field))
        ):
            return None
        if not _relation_target_ready(state, app_label, model_key, new_field):
            return None
        return frozenset({model_key})

    return None


def _is_stateless_sql(operation: Operation) -> bool:
    return (
        type(operation) is RunSQL
        and isinstance(operation, RunSQL)
        and not operation.state_operations
    )


def _flush_delayed_apps(project_state: ProjectState) -> None:
    if project_state.is_delayed:
        project_state.clear_delayed_apps_cache()
        project_state.is_delayed = False


def _fast_find_reload_model(
    self: ProjectState,
    app_label: str,
    model_name: str,
    delay: bool = False,
) -> set[tuple[str, str]]:
    scoped: frozenset[tuple[str, str]] | None = getattr(_ACTIVE, "scoped_targets", None)
    if (
        scoped is not None
        and getattr(_ACTIVE, "scoped_state", None) is self
        and (app_label, model_name) in scoped
    ):
        self.is_delayed = True
        targets = set(scoped)
        try:
            old_model: Any = self.apps.get_model(app_label, model_name)
        except LookupError:
            pass
        else:
            for m2m_field in old_model._meta.local_many_to_many:
                through = m2m_field.remote_field.through
                if (
                    through is not None
                    and not isinstance(through, str)
                    and through._meta.auto_created
                ):
                    targets.add((through._meta.app_label, through._meta.model_name))
        return targets
    result: set[tuple[str, str]] = _HOOKS.orig_find_reload_model(
        self, app_label, model_name, delay=delay
    )
    return result


def _fast_apply(
    self: Migration,
    project_state: ProjectState,
    schema_editor: Any,
    collect_sql: bool = False,
) -> ProjectState:
    if getattr(_ACTIVE, "disabled", False) or not is_enabled():
        _flush_delayed_apps(project_state)
        result: ProjectState = _HOOKS.orig_apply(
            self, project_state, schema_editor, collect_sql=collect_sql
        )
        return result

    try:
        for operation in self.operations:
            collected_sql_before = 0
            if collect_sql:
                schema_editor.collected_sql.append("--")
                schema_editor.collected_sql.append(f"-- {operation.describe()}")
                schema_editor.collected_sql.append("--")
                if not operation.reduces_to_sql:
                    schema_editor.collected_sql.append(
                        "-- THIS OPERATION CANNOT BE WRITTEN AS SQL"
                    )
                    continue
                collected_sql_before = len(schema_editor.collected_sql)

            scoped_targets = _scoped_reload_targets(
                self.app_label, operation, project_state
            )
            if scoped_targets is None:
                if not _is_stateless_sql(operation):
                    _flush_delayed_apps(project_state)
                    if (
                        type(operation) is RunPython
                        and "apps" not in project_state.__dict__
                    ):
                        # RunPython has a no-op state_forwards and reads only
                        # old_state.apps; materialize once before clone() so
                        # the following op reuses the warm registry. Flushed
                        # DDL ops stay lazy so state_forwards skips stock
                        # reload_model churn.
                        _ = project_state.apps
            elif (
                "apps" not in project_state.__dict__
                and type(operation) not in _NOOP_DB_OPS
            ):
                # Materialize once before clone() so old_state gets a cheap clone
                # and project_state only reloads the single target model.
                _ = project_state.apps

            old_state = project_state.clone()
            if scoped_targets is not None:
                prev_targets = getattr(_ACTIVE, "scoped_targets", None)
                prev_state = getattr(_ACTIVE, "scoped_state", None)
                _ACTIVE.scoped_targets = scoped_targets
                _ACTIVE.scoped_state = project_state
                try:
                    operation.state_forwards(self.app_label, project_state)
                finally:
                    _ACTIVE.scoped_targets = prev_targets
                    _ACTIVE.scoped_state = prev_state
            else:
                operation.state_forwards(self.app_label, project_state)

            atomic_operation = operation.atomic or (
                self.atomic and operation.atomic is not False
            )
            if not schema_editor.atomic_migration and atomic_operation:
                with atomic(schema_editor.connection.alias):
                    operation.database_forwards(
                        self.app_label, schema_editor, old_state, project_state
                    )
            else:
                operation.database_forwards(
                    self.app_label, schema_editor, old_state, project_state
                )
            if collect_sql and collected_sql_before == len(schema_editor.collected_sql):
                schema_editor.collected_sql.append("-- (no-op)")
    finally:
        # Direct Migration.apply() callers outside MigrationExecutor.migrate()
        # (e.g. migration tests that immediately call migration.unapply()) must
        # never observe a delayed StateApps cache.
        if not getattr(_ACTIVE, "in_executor_migrate", False):
            _flush_delayed_apps(project_state)
    return project_state


def _fast_executor_migrate(
    self: MigrationExecutor,
    targets: Any,
    plan: Any = None,
    state: ProjectState | None = None,
    fake: bool = False,
    fake_initial: bool = False,
) -> ProjectState:
    prev_in_executor = getattr(_ACTIVE, "in_executor_migrate", False)
    _ACTIVE.in_executor_migrate = True
    result: ProjectState | None = None
    try:
        result = _HOOKS.orig_executor_migrate(
            self,
            targets,
            plan=plan,
            state=state,
            fake=fake,
            fake_initial=fake_initial,
        )
        assert result is not None
        return result
    finally:
        _ACTIVE.in_executor_migrate = prev_in_executor
        if not prev_in_executor:
            if result is not None:
                _flush_delayed_apps(result)
            elif state is not None:
                _flush_delayed_apps(state)


def install_fast_migrate() -> bool:
    """Install the scoped reload hooks on Django's forward migration path.

    Returns True when active, or False when disabled by ``FI_FAST_MIGRATE`` or
    when the running Django release does not match the verified 5.1 internals
    (fail-open to stock Django).
    """
    if not is_enabled():
        return False

    with _LOCK:
        if _HOOKS.installed:
            return True
        if not _is_compatible_django():
            logger.warning(
                "fast_migrate skipped: Django %s does not match supported %s.%s",
                django.get_version(),
                SUPPORTED_DJANGO_MINOR[0],
                SUPPORTED_DJANGO_MINOR[1],
            )
            return False

        _HOOKS.orig_apply = _patch_attr(Migration, "apply", _fast_apply)
        _HOOKS.orig_find_reload_model = _patch_attr(
            ProjectState, "_find_reload_model", _fast_find_reload_model
        )
        _HOOKS.orig_executor_migrate = _patch_attr(
            MigrationExecutor, "migrate", _fast_executor_migrate
        )
        _HOOKS.installed = True
        return True


def uninstall_fast_migrate() -> None:
    """Restore stock Django migration methods."""
    with _LOCK:
        if not _HOOKS.installed:
            return
        _patch_attr(Migration, "apply", _HOOKS.orig_apply)
        _patch_attr(ProjectState, "_find_reload_model", _HOOKS.orig_find_reload_model)
        _patch_attr(MigrationExecutor, "migrate", _HOOKS.orig_executor_migrate)
        _HOOKS.orig_apply = None
        _HOOKS.orig_find_reload_model = None
        _HOOKS.orig_executor_migrate = None
        _HOOKS.installed = False
