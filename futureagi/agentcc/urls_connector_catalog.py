"""Connector catalog routes under /agentcc/connectors/."""

from django.urls import path

from agentcc.views.connector_catalog import (
    ConnectorCatalogAppView,
    ConnectorCatalogListView,
)

urlpatterns = [
    path(
        "connectors/catalog/",
        ConnectorCatalogListView.as_view(),
        name="agentcc-connector-catalog",
    ),
    path(
        "connectors/catalog/<str:app_id>/",
        ConnectorCatalogAppView.as_view(),
        name="agentcc-connector-catalog-app",
    ),
]
