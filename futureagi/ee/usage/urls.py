"""Shippable EE URL patterns.

Cloud billing/admin URLs live in ``ee.cloud.urls``, which ``tfc/urls.py``
mounts ahead of this module, so on Cloud its billed ``v2/retention/*`` views
answer first. This module exposes ``custom-billing/``, ``retention-policy/``
(on Cloud its GET defers to the billed view and its writes are refused),
``v2/sandbox-entitlement/``, the self-hosted ``v2/retention/*`` fallback
(only when ``ee.cloud`` is absent; writes answer 409 while no deletion worker
runs), and the billing ledger routes under ``ledger/v1/`` (only when Cloud or
a billing price catalog is present). Mounted at ``usage/`` (``tfc/urls.py``).
"""

from django.apps import apps
from django.conf import settings
from django.urls import path

from ee.usage.services.rating import CATALOG_FILE, catalog_dir
from ee.usage.views.custom_billing import CustomBillingSummaryView
from ee.usage.views.ledger_ingest import UsageEventIngestView
from ee.usage.views.ledger_read import (
    BalanceView,
    EntriesView,
    InvoicesView,
    UsageView,
    WorkspaceEntriesView,
    WorkspaceUsageView,
)
from ee.usage.views.retention_policy import (
    RetentionPolicyPreviewView,
    RetentionPolicyUpdateView,
    RetentionPolicyView,
)
from ee.usage.views.sandbox_entitlement import SandboxEntitlementView


def _has_ledger_catalog() -> bool:
    """Expose ``ledger/v1/*`` routes only when Cloud or a price catalog is configured."""
    if apps.is_installed("ee.cloud.control_plane"):
        return True
    configured = getattr(settings, "BILLING_PRICE_CATALOG_DIR", None)
    if configured:
        cdir = catalog_dir()
        return cdir.is_dir() and any(CATALOG_FILE.match(p.name) for p in cdir.iterdir())
    cdir = catalog_dir()
    return cdir.is_dir() and any(CATALOG_FILE.match(p.name) for p in cdir.iterdir())


urlpatterns: list[path] = [
    path(
        "custom-billing/",
        CustomBillingSummaryView.as_view(),
        name="custom-billing-summary",
    ),
    path(
        "retention-policy/",
        RetentionPolicyView.as_view(),
        name="retention-policy",
    ),
    path(
        "v2/sandbox-entitlement/",
        SandboxEntitlementView.as_view(),
        name="v2-sandbox-entitlement",
    ),
]

# On Cloud deployments, ee.cloud.urls owns the billed v2/retention/* endpoints.
# Only expose self-hosted fallback v2/retention/* routes when ee.cloud is absent.
if not apps.is_installed("ee.cloud.control_plane"):
    urlpatterns += [
        path(
            "v2/retention/",
            RetentionPolicyView.as_view(),
            name="v2-retention",
        ),
        path(
            "v2/retention/preview/",
            RetentionPolicyPreviewView.as_view(),
            name="v2-retention-preview",
        ),
        path(
            "v2/retention/update/",
            RetentionPolicyUpdateView.as_view(),
            name="v2-retention-update",
        ),
    ]

if _has_ledger_catalog():
    urlpatterns += [
        path(
            "ledger/v1/events/",
            UsageEventIngestView.as_view(),
            name="ledger-v1-events",
        ),
        path("ledger/v1/balance/", BalanceView.as_view(), name="ledger-v1-balance"),
        path("ledger/v1/entries/", EntriesView.as_view(), name="ledger-v1-entries"),
        path("ledger/v1/usage/", UsageView.as_view(), name="ledger-v1-usage"),
        path("ledger/v1/invoices/", InvoicesView.as_view(), name="ledger-v1-invoices"),
        path(
            "ledger/v1/workspaces/<str:workspace_id>/usage/",
            WorkspaceUsageView.as_view(),
            name="ledger-v1-workspace-usage",
        ),
        path(
            "ledger/v1/workspaces/<str:workspace_id>/entries/",
            WorkspaceEntriesView.as_view(),
            name="ledger-v1-workspace-entries",
        ),
    ]
