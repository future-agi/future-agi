"""Unit tests for locking workspace and membership rows during dataset export chunk verification."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
import uuid
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _ensure_futureagi_on_path() -> None:
    repo_futureagi = str(Path(__file__).resolve().parents[2])
    if repo_futureagi not in sys.path:
        sys.path.insert(0, repo_futureagi)


_ensure_futureagi_on_path()


def _load_export_scope():
    cached = sys.modules.get("tracer.services.dataset_export_scope")
    if cached is not None:
        return cached
    if importlib.util.find_spec("django") is not None:
        from tracer.services import dataset_export_scope

        return dataset_export_scope

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "django" not in sys.modules:
        _mod("django")
        _mod("django.db", transaction=SimpleNamespace(atomic=lambda: nullcontext()))

        class _Q:
            def __init__(self, *args, **kwargs):
                pass

            def __or__(self, other):
                return self

        _mod("django.db.models", Exists=MagicMock(), OuterRef=MagicMock(), Q=_Q)
    if "temporalio" not in sys.modules:
        _mod("temporalio")

        class _ApplicationError(Exception):
            def __init__(self, message, *args, type=None, non_retryable=False):
                super().__init__(message)
                self.type = type
                self.non_retryable = non_retryable

        _mod("temporalio.exceptions", ApplicationError=_ApplicationError)
    if "accounts" not in sys.modules:
        _mod("accounts")
        _mod("accounts.models", Organization=MagicMock(), User=MagicMock())
        _mod(
            "accounts.models.organization_membership",
            OrganizationMembership=SimpleNamespace(_base_manager=MagicMock()),
        )
        _mod(
            "accounts.models.workspace",
            Workspace=SimpleNamespace(
                objects=MagicMock(), no_workspace_objects=MagicMock()
            ),
            WorkspaceMembership=SimpleNamespace(_base_manager=MagicMock()),
        )
    if "model_hub" not in sys.modules:
        _mod("model_hub")
        _mod("model_hub.models")
        _mod("model_hub.models.choices", StatusType=SimpleNamespace(FAILED="failed"))
        _mod(
            "model_hub.models.develop_dataset",
            Cell=MagicMock(),
            Column=MagicMock(),
            Dataset=SimpleNamespace(no_workspace_objects=MagicMock()),
        )
    if "tfc.routers" not in sys.modules:
        if "tfc" not in sys.modules:
            _mod("tfc")
        _mod("tfc.routers", force_primary=lambda: nullcontext())
    if "tfc.utils.base_viewset" not in sys.modules:
        _mod(
            "tfc.utils.base_viewset",
            no_rows_q=lambda: MagicMock(),
            withholds_workspace_rows=lambda: False,
        )
    if "tracer.models.project" not in sys.modules:
        _mod("tracer")
        _mod("tracer.models")
        _mod(
            "tracer.models.project",
            Project=SimpleNamespace(no_workspace_objects=MagicMock()),
        )
    if "tracer.services.clickhouse.v2.span_reader" not in sys.modules:
        _mod("tracer.services")
        _mod("tracer.services.clickhouse")
        _mod("tracer.services.clickhouse.v2")

        class _ConflictingSpanOwnerError(Exception):
            pass

        _mod(
            "tracer.services.clickhouse.v2.span_reader",
            ConflictingSpanOwnerError=_ConflictingSpanOwnerError,
        )

    target = (
        Path(__file__).resolve().parents[1] / "services" / "dataset_export_scope.py"
    )
    spec = importlib.util.spec_from_file_location(
        "tracer.services.dataset_export_scope", target
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["tracer.services.dataset_export_scope"] = module
    spec.loader.exec_module(module)
    return module


def test_lock_export_scope_rows_locks_all_scope_rows_in_order():
    des = _load_export_scope()
    lock_order: list[str] = []

    def _make_manager(label: str):
        qs = MagicMock()
        qs.using.return_value = qs

        def _sfu(*args, **kwargs):
            assert kwargs.get("no_key") is True
            lock_order.append(label)
            return qs

        qs.select_for_update.side_effect = _sfu
        qs.filter.return_value = qs
        qs.order_by.return_value = qs
        qs.values.return_value = []
        return qs

    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    user_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    project_id = uuid.uuid4()

    org_mem_mod = importlib.import_module("accounts.models.organization_membership")
    ws_mod = importlib.import_module("accounts.models.workspace")

    with (
        patch.object(
            des,
            "Dataset",
            SimpleNamespace(no_workspace_objects=_make_manager("dataset")),
        ),
        patch.object(
            des,
            "Project",
            SimpleNamespace(no_workspace_objects=_make_manager("project")),
        ),
        patch.object(
            des,
            "Workspace",
            SimpleNamespace(no_workspace_objects=_make_manager("workspace")),
        ),
        patch.object(
            org_mem_mod,
            "OrganizationMembership",
            SimpleNamespace(_base_manager=_make_manager("org_membership")),
        ),
        patch.object(
            ws_mod,
            "WorkspaceMembership",
            SimpleNamespace(_base_manager=_make_manager("ws_membership")),
        ),
    ):
        des._lock_export_scope_rows(
            dataset_id,
            project_id,
            organization_id=org_id,
            workspace_id=ws_id,
            user_id=user_id,
        )

    assert lock_order == [
        "dataset",
        "project",
        "org_membership",
        "workspace",
        "ws_membership",
    ]


def test_lock_export_scope_rows_skips_workspace_locks_for_org_wide_scope():
    des = _load_export_scope()
    lock_order: list[str] = []

    def _make_manager(label: str):
        qs = MagicMock()
        qs.using.return_value = qs

        def _sfu(*args, **kwargs):
            lock_order.append(label)
            return qs

        qs.select_for_update.side_effect = _sfu
        qs.filter.return_value = qs
        qs.order_by.return_value = qs
        qs.values.return_value = []
        return qs

    org_mem_mod = importlib.import_module("accounts.models.organization_membership")
    ws_mod = importlib.import_module("accounts.models.workspace")

    with (
        patch.object(
            des,
            "Dataset",
            SimpleNamespace(no_workspace_objects=_make_manager("dataset")),
        ),
        patch.object(
            des,
            "Project",
            SimpleNamespace(no_workspace_objects=_make_manager("project")),
        ),
        patch.object(
            des,
            "Workspace",
            SimpleNamespace(no_workspace_objects=_make_manager("workspace")),
        ),
        patch.object(
            org_mem_mod,
            "OrganizationMembership",
            SimpleNamespace(_base_manager=_make_manager("org_membership")),
        ),
        patch.object(
            ws_mod,
            "WorkspaceMembership",
            SimpleNamespace(_base_manager=_make_manager("ws_membership")),
        ),
    ):
        des._lock_export_scope_rows(
            uuid.uuid4(),
            uuid.uuid4(),
            organization_id=uuid.uuid4(),
            workspace_id=None,
            user_id=uuid.uuid4(),
        )

    assert lock_order == ["dataset", "project", "org_membership"]
