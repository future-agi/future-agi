"""URL routes for Connected Accounts (`/agentcc/account-pools*`).

Every route accepts an optional trailing slash (`/?$`) so frontend `axios` calls
without trailing slashes (e.g. `POST /agentcc/account-pools`,
`PATCH /agentcc/account-pools/<id>`, `POST /agentcc/account-pools/test`) work
without Django `APPEND_SLASH` failures.
"""

from django.urls import re_path

from agentcc.views.account_pool_analytics import AccountPoolsAnalyticsView
from agentcc.views.account_pools import (
    AccountPoolOAuthExchangeView,
    AccountPoolsCollectionView,
    AccountPoolsDetailView,
    AccountPoolsHealthView,
    AccountPoolsModelsRefreshView,
    AccountPoolsModelsView,
    AccountPoolsOAuthCallbackView,
    AccountPoolsOAuthClientConfigView,
    AccountPoolsOAuthRefreshView,
    AccountPoolsOAuthStartView,
    AccountPoolsPolicyView,
    AccountPoolsTestView,
)

urlpatterns = [
    re_path(
        r"^account-pools/?$",
        AccountPoolsCollectionView.as_view(),
        name="agentcc-account-pools-list",
    ),
    re_path(
        r"^account-pools/analytics/?$",
        AccountPoolsAnalyticsView.as_view(),
        name="agentcc-account-pools-analytics",
    ),
    re_path(
        r"^account-pools/models/?$",
        AccountPoolsModelsView.as_view(),
        name="agentcc-account-pools-models",
    ),
    re_path(
        r"^account-pools/models/refresh/?$",
        AccountPoolsModelsRefreshView.as_view(),
        name="agentcc-account-pools-models-refresh",
    ),
    re_path(
        r"^account-pools/health/?$",
        AccountPoolsHealthView.as_view(),
        name="agentcc-account-pools-health",
    ),
    re_path(
        r"^account-pools/policy/?$",
        AccountPoolsPolicyView.as_view(),
        name="agentcc-account-pools-policy",
    ),
    re_path(
        r"^account-pools/test/?$",
        AccountPoolsTestView.as_view(),
        name="agentcc-account-pools-test",
    ),
    re_path(
        r"^account-pools/oauth/start/?$",
        AccountPoolsOAuthStartView.as_view(),
        name="agentcc-account-pools-oauth-start",
    ),
    re_path(
        r"^account-pools/oauth/exchange/?$",
        AccountPoolOAuthExchangeView.as_view(),
        name="agentcc-account-pools-oauth-exchange",
    ),
    re_path(
        r"^account-pools/oauth/callback/?$",
        AccountPoolsOAuthCallbackView.as_view(),
        name="agentcc-account-pools-oauth-callback",
    ),
    re_path(
        r"^account-pools/oauth/client-config/?$",
        AccountPoolsOAuthClientConfigView.as_view(),
        name="agentcc-account-pools-oauth-client-config",
    ),
    re_path(
        r"^account-pools/(?P<account_id>[A-Za-z0-9_-]+)/oauth/refresh/?$",
        AccountPoolsOAuthRefreshView.as_view(),
        name="agentcc-account-pools-oauth-refresh",
    ),
    re_path(
        r"^account-pools/(?P<account_id>[A-Za-z0-9_-]+)/?$",
        AccountPoolsDetailView.as_view(),
        name="agentcc-account-pools-detail",
    ),
]
