"""What vendors and end users' browsers ask for in a hosted connect with the
organization's own app's client, under /connect/.

Included at the site root from tfc/urls.py: a vendor's consent page and the
address bar name the organization's app, so these paths name no product.
"""

from django.urls import path, re_path

from agentcc.views.hosted_connect_client import (
    app_client_document,
    app_logo,
    app_mark,
)
from agentcc.views.mcp_connect import connect_callback

urlpatterns = [
    path("connect/callback/", connect_callback, name="agentcc-hosted-callback"),
    re_path(
        r"^connect/callback/(?P<part>[0-9a-f]{16})/$",
        connect_callback,
        name="agentcc-hosted-issuer-callback",
    ),
    path(
        "connect/clients/<str:signed>.json",
        app_client_document,
        name="agentcc-hosted-app-client",
    ),
    path("connect/app-mark/<str:signed>.svg", app_mark, name="agentcc-hosted-app-mark"),
    path("connect/app-logo/<str:signed>.png", app_logo, name="agentcc-hosted-app-logo"),
]
