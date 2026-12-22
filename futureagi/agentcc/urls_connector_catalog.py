"""Connector catalog routes under /agentcc/connectors/."""

from django.urls import path

from agentcc.views.connector_catalog import (
    ConnectorAddView,
    ConnectorCatalogAppView,
    ConnectorCatalogListView,
    ConnectorConnectionScopeView,
    ConnectorParitySummaryView,
    ConnectorPartValuesView,
    ConnectorToolRouterView,
    ConnectorVirtualBundleView,
)

urlpatterns = [
    path(
        "connectors/router/",
        ConnectorToolRouterView.as_view(),
        name="agentcc-connector-tool-router",
    ),
    path(
        "connectors/parity-summary/",
        ConnectorParitySummaryView.as_view(),
        name="agentcc-connector-parity-summary",
    ),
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
    path(
        "connectors/apps/<str:app_id>/part-values/",
        ConnectorPartValuesView.as_view(),
        name="agentcc-connector-part-values",
    ),
    path(
        "connectors/apps/<str:app_id>/connection/",
        ConnectorConnectionScopeView.as_view(),
        name="agentcc-connector-connection-scope",
    ),
]
