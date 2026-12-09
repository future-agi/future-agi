import React from "react";
import { expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import WidgetEditorView from "../WidgetEditorView";

const query = vi.hoisted(() => ({ mutate: vi.fn(), reset: vi.fn() }));
const dashboard = {
  id: "dashboard",
  widgets: [
    {
      id: "widget",
      name: "Cost over time",
      chart_config: { chart_type: "table" },
      query_config: {
        time_range: { preset: "7D" },
        granularity: "day",
        metrics: [
          {
            id: "cost",
            name: "cost",
            display_name: "Cost",
            type: "system_metric",
            source: "traces",
            aggregation: "sum",
          },
        ],
      },
    },
  ],
};
const catalog = {
  metrics: [],
  isLoading: false,
  hasNextPage: false,
  fetchNextPage: vi.fn(),
};
const inventory = { filteredAttributes: [], inventoryControlProps: {} };
vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({ data: dashboard, isLoading: false }),
  useDashboardQuery: () => query,
  useCreateWidget: () => ({}),
  useUpdateWidget: () => ({}),
  useDeleteWidget: () => ({}),
  useReorderWidgets: () => ({}),
  useSimulationAgents: () => ({ data: [] }),
  usePropertyCatalog: () => catalog,
  useLegacyDashboardMetricsPaginated: () => catalog,
  isPropertyCatalogNotReadyError: () => false,
}));
vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ dashboardId: "dashboard", widgetId: "widget" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace" }),
}));
vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => ({ canDelete: true, isReadOnly: false }),
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("src/components/filter-value-label", () => ({
  default: () => null,
  useResolvedFilterOptions: () => ({ options: [] }),
  shouldShowFilterValueContinuation: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useLegacyCursorAttributeInventory: () => inventory,
  attributeInventoryKey: ({ key, type }) => `${key}:${type}`,
}));

const complete = {
  query_complete: true,
  query_status: "complete",
  query_sampled: false,
};
const response = (estimated, value) => ({
  data: {
    result: {
      ...complete,
      estimated,
      metrics: [
        {
          ...complete,
          name: "cost",
          aggregation: "sum",
          series: [
            {
              name: "total",
              data: [{ timestamp: "2026-11-01T00:00:00Z", value }],
            },
          ],
        },
      ],
    },
  },
});

it("labels estimated values only for the active editor preview", async () => {
  render(<WidgetEditorView />);
  await waitFor(() => expect(query.mutate).toHaveBeenCalledTimes(1));
  act(() => query.mutate.mock.calls[0][1].onSuccess(response(true, 8)));
  expect(screen.getAllByRole("cell", { name: "8" })[0]).toBeVisible();
  expect(screen.getByText("Estimated (sampled)")).toBeVisible();

  fireEvent.click(screen.getByRole("button", { name: "30D" }));
  expect(screen.queryByText("Estimated (sampled)")).not.toBeInTheDocument();
  await waitFor(() => expect(query.mutate).toHaveBeenCalledTimes(2));
  act(() => query.mutate.mock.calls[1][1].onSuccess(response(false, 2)));
  expect(screen.getAllByRole("cell", { name: "2" })[0]).toBeVisible();
  expect(screen.queryByText("Estimated (sampled)")).not.toBeInTheDocument();
});
