"""Hosted connect, slice 4: list and revoke an app's end-user connections
(agentcc/docs/HOSTED-CONNECT-END-USERS.md, section 5). Included next to the
other hosted connect routes in agentcc/urls.py."""

from django.urls import path

from agentcc.views.hosted_connect_accounts import (
    EndUserAccountsView,
    EndUserConnectionsView,
    EndUserConnectionView,
)

urlpatterns = [
    path(
        "end-users/accounts/",
        EndUserConnectionsView.as_view(),
        name="agentcc-end-user-connections",
    ),
    path(
        "end-users/accounts/<uuid:credential_id>/",
        EndUserConnectionView.as_view(),
        name="agentcc-end-user-connection",
    ),
    path(
        "end-users/<str:external_user_id>/accounts/",
        EndUserAccountsView.as_view(),
        name="agentcc-end-user-accounts",
    ),
]
