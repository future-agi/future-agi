"""URL routing for Environment Hub upstream pull-through endpoints (wired into simulate/urls.py in Wave 2)."""

from __future__ import annotations

from django.urls import path

from simulate.views.env_hub_upstream import EnvHubUpstreamPrepareView

urlpatterns = [
    path(
        "api/hub/environments/<str:handle>/<str:name>/prepare/",
        EnvHubUpstreamPrepareView.as_view(),
        name="env-hub-upstream-prepare",
    ),
]

__all__ = ["urlpatterns"]
