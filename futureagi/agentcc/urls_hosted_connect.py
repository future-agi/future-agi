"""Hosted connect for an app's own end users
(agentcc/docs/HOSTED-CONNECT-END-USERS.md): the link mint and the hosted
start page. Included ahead of the router in agentcc/urls.py."""

from django.urls import path

from agentcc.views.hosted_connect import (
    HostedConnectConfirmView,
    HostedConnectLinkView,
    HostedConnectSettingsView,
    hosted_connect_continue,
    hosted_connect_start,
)

urlpatterns = [
    path(
        "connect-links/",
        HostedConnectLinkView.as_view(),
        name="agentcc-hosted-connect-links",
    ),
    path(
        "connect-links/<str:link_id>/confirm/",
        HostedConnectConfirmView.as_view(),
        name="agentcc-hosted-connect-confirm",
    ),
    path(
        "hosted-connect-settings/",
        HostedConnectSettingsView.as_view(),
        name="agentcc-hosted-connect-settings",
    ),
    path(
        "hosted-connect/<str:org_id>/<str:link_id>/continue/",
        hosted_connect_continue,
        name="agentcc-hosted-connect-continue",
    ),
    path(
        "hosted-connect/<str:org_id>/start/",
        hosted_connect_start,
        name="agentcc-hosted-connect-start",
    ),
]
