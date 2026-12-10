import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render } from "src/utils/test-utils";

import BreakDownDrawer from "../BreakDownDrawer";
import NoWorkspaceUsageTable from "../EvalutionsBreakdownTable";

const mocks = vi.hoisted(() => {
  const request = vi.fn();
  request.get = vi.fn();
  return { request, grid: null };
});

vi.mock("src/utils/axios", () => ({
  default: mocks.request,
  endpoints: {
    settings: {
      workspaceUsage: "/usage/workspace-eval-summary/",
      usageTotals: "/usage/workspace-usage-summary/",
    },
  },
}));
vi.mock("ag-grid-react", async () => {
  const { forwardRef } = await import("react");
  return {
    AgGridReact: forwardRef(function MockGrid(props, _ref) {
      mocks.grid = props;
      return null;
    }),
  };
});
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));

// Another workspace than the tab's current one: the summary reads it, so the
// request names it in its own X-Workspace-Id header.
const WORKSPACE_ID = "ws-reviewed";
const MONTH = "march_2026";

const SUMMARY = {
  data: {
    result: {
      evaluations: [{ name: "sample_eval", cost: 1.5, count: 3 }],
      total: { cost: 1.5, count: 3 },
    },
  },
};

// Hand the grid its data source the way AG Grid does, then load one page.
async function loadRows() {
  const api = { setGridOption: vi.fn() };
  await act(async () => {
    mocks.grid.onGridReady({ api });
  });
  const [, dataSource] = api.setGridOption.mock.calls.find(
    ([option]) => option === "serverSideDatasource",
  );
  const params = { api, success: vi.fn(), fail: vi.fn() };
  await act(async () => {
    await dataSource.getRows(params);
  });
  expect(params.fail).not.toHaveBeenCalled();
  return params;
}

describe("workspace evaluation summary requests name their workspace", () => {
  beforeEach(() => {
    mocks.grid = null;
    mocks.request.mockReset();
    mocks.request.get.mockReset();
    mocks.request.mockResolvedValue(SUMMARY);
  });

  afterEach(() => cleanup());

  it("the cost breakdown drawer names its workspace in the request header", async () => {
    render(
      <BreakDownDrawer
        open
        onClose={vi.fn()}
        selectedWorkspace={{ id: WORKSPACE_ID, name: "Reviewed workspace" }}
        currentTab="cost"
        selectedMonth={MONTH}
      />,
    );

    const params = await loadRows();

    expect(mocks.request).toHaveBeenCalledExactlyOnceWith(
      "/usage/workspace-eval-summary/",
      {
        params: { workspace_id: WORKSPACE_ID, month: 3, year: 2026 },
        headers: { "X-Workspace-Id": WORKSPACE_ID },
      },
    );
    expect(params.success).toHaveBeenCalledWith({
      rowData: SUMMARY.data.result.evaluations,
      rowCount: 1,
    });
  });

  it("the single-workspace evaluations table names its workspace in the request header", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <NoWorkspaceUsageTable
          currentTab="cost"
          selectedMonth={MONTH}
          workspaceId={WORKSPACE_ID}
        />
      </QueryClientProvider>,
    );

    const params = await loadRows();

    expect(mocks.request).toHaveBeenCalledExactlyOnceWith(
      "/usage/workspace-eval-summary/",
      {
        params: { workspace_id: WORKSPACE_ID, month: 3, year: 2026 },
        headers: { "X-Workspace-Id": WORKSPACE_ID },
      },
    );
    // With its workspace given, the table does not look one up.
    expect(mocks.request.get).not.toHaveBeenCalled();
    expect(params.success).toHaveBeenCalledWith({
      rowData: SUMMARY.data.result.evaluations,
      rowCount: 1,
    });
  });
});
