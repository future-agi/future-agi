"""Connector catalog routes under /agentcc/connectors/."""

from django.urls import path

from agentcc.views.connector_catalog import (
    ConnectorAddView,
    ConnectorCatalogAppView,
    ConnectorCatalogListView,
    ConnectorVirtualBundleView,
)

urlpatterns = [
    path(
        "connectors/virtual-bundles/",
        ConnectorVirtualBundleView.as_view(),
        name="agentcc-connector-virtual-bundles",
    ),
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
    path(
        "connectors/apps/<str:app_id>/add/",
        ConnectorAddView.as_view(),
        name="agentcc-connector-add",
    ),
]
