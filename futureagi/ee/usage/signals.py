"""Signal receivers that sync gateway log storage policy updates to the Go gateway."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

import structlog
from django.db import transaction
from django.db.models.signals import post_delete, post_save

logger = structlog.get_logger(__name__)

_SUPPRESS_RETENTION_PUSH: ContextVar[bool] = ContextVar(
    "suppress_gateway_retention_push", default=False
)
_ENTITLEMENT_LOG_STORAGE_FEATURES = frozenset(
    {
        "gateway_log_storage_mode",
        "gateway_logs_storage_mode",
        "gateway_log_storage_enabled",
    }
)
_CONNECTED = False


@contextmanager
def suppress_gateway_retention_push():
    """Suppress signal-triggered gateway pushes while the caller pushes explicitly."""
    token = _SUPPRESS_RETENTION_PUSH.set(True)
    try:
        yield
    finally:
        _SUPPRESS_RETENTION_PUSH.reset(token)


def _push_gateway_org_config(org_id: str) -> None:
    try:
        from agentcc.services import config_push

        push_fn = getattr(config_push, "push_active_org_config", None)
        if push_fn is not None:
            push_fn(str(org_id))
    except Exception:  # noqa: BLE001 - best-effort gateway config push
        logger.warning(
            "retention_signal_gateway_config_push_failed",
            org_id=str(org_id),
        )


def _schedule_gateway_push(org_id: object) -> None:
    if not org_id or _SUPPRESS_RETENTION_PUSH.get():
        return
    org_id_str = str(org_id)
    transaction.on_commit(lambda: _push_gateway_org_config(org_id_str))


def _on_retention_policy_change(sender, instance, **kwargs) -> None:
    del sender, kwargs
    if getattr(instance, "data_type", None) == "gateway_logs":
        _schedule_gateway_push(getattr(instance, "organization_id", None))


def _on_plan_entitlement_change(sender, instance, **kwargs) -> None:
    del sender, kwargs
    if getattr(instance, "feature", None) in _ENTITLEMENT_LOG_STORAGE_FEATURES:
        _schedule_gateway_push(getattr(instance, "organization_id", None))


def connect_signals() -> None:
    """Connect retention and entitlement post_save/post_delete receivers once."""
    global _CONNECTED
    if _CONNECTED:
        return
    from ee.usage.models.retention_policy import OrganizationRetentionPolicy
    from ee.usage.models.usage import PlanEntitlement

    post_save.connect(
        _on_retention_policy_change,
        sender=OrganizationRetentionPolicy,
        dispatch_uid="usage_retention_policy_gateway_push_save",
    )
    post_delete.connect(
        _on_retention_policy_change,
        sender=OrganizationRetentionPolicy,
        dispatch_uid="usage_retention_policy_gateway_push_delete",
    )
    post_save.connect(
        _on_plan_entitlement_change,
        sender=PlanEntitlement,
        dispatch_uid="usage_entitlement_gateway_push_save",
    )
    post_delete.connect(
        _on_plan_entitlement_change,
        sender=PlanEntitlement,
        dispatch_uid="usage_entitlement_gateway_push_delete",
    )
    _CONNECTED = True
