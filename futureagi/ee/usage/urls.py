"""Shippable EE URL patterns.

Cloud billing/admin and retention URLs live in ``ee.cloud.urls`` (the open app
has no deletion worker, so retention controls are never mounted here).
This module exposes ``custom-billing/``, ``v2/sandbox-entitlement/``, and the
billing ledger routes under ``ledger/v1/``. Mounted at ``usage/`` (``tfc/urls.py``).
"""

from django.urls import path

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
from ee.usage.views.sandbox_entitlement import SandboxEntitlementView

urlpatterns: list[path] = [
    path(
        "custom-billing/",
        CustomBillingSummaryView.as_view(),
        name="custom-billing-summary",
    ),
    path(
        "v2/sandbox-entitlement/",
        SandboxEntitlementView.as_view(),
        name="v2-sandbox-entitlement",
    ),
    path("ledger/v1/events/", UsageEventIngestView.as_view(), name="ledger-v1-events"),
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
