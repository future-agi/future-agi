import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import BreakDownDrawer from "../BreakDownDrawer";
import NoWorkspaceUsageTable from "../EvalutionsBreakdownTable";

// Both breakdowns read /usage/workspace-eval-summary/ for a workspace the user
// picked (a row of the workspaces table, the workspace dropdown, or the
// workspace in a settings URL), while every request also carries the tab's own
// workspace as the default X-Workspace-Id. The backend refuses a request whose
// workspace header and workspace_id query name different workspaces
// (accounts/services/scope_selection.py:explicit_scope_id), so each read must
// send the chosen workspace as its header too.

const mocks = vi.hoisted(() => {
  // The components call the instance itself: axiosInstance(url, config).
  const request = vi.fn();
  request.get = vi.fn();
  request.defaults = { headers: { common: {} } };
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
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../CustomCells", () => ({
  EvaluationCellRender: () => null,
  TotalCellRenderer: () => null,
}));

const TAB_WORKSPACE = "11111111-1111-4111-8111-111111111111";
const CHOSEN_WORKSPACE = "22222222-2222-4222-8222-222222222222";
const SELECTED_MONTH = "march_2026";
const EVALUATIONS = [{ name: "tone_check", cost: 1.5, count: 3 }];

const expectedRead = [
  "/usage/workspace-eval-summary/",
  {
    params: { workspace_id: CHOSEN_WORKSPACE, month: 3, year: 2026 },
    headers: { "X-Workspace-Id": CHOSEN_WORKSPACE },
  },
];

// The grids set their datasource from onGridReady rather than as a prop.
function datasourceFromGrid() {
  const setGridOption = vi.fn();
  mocks.grid.onGridReady({ api: { setGridOption } });
  expect(setGridOption).toHaveBeenCalledWith(
    "serverSideDatasource",
    expect.any(Object),
  );
  return setGridOption.mock.calls[0][1];
}

async function readRows() {
  const params = {
    success: vi.fn(),
    fail: vi.fn(),
    api: { setGridOption: vi.fn() },
  };
  await act(async () => {
    await datasourceFromGrid().getRows(params);
  });
  expect(params.fail).not.toHaveBeenCalled();
  return params;
}

beforeEach(() => {
  mocks.grid = null;
  mocks.request.mockReset();
  mocks.request.get.mockReset();
  mocks.request.defaults.headers.common = { "X-Workspace-Id": TAB_WORKSPACE };
  mocks.request.mockResolvedValue({
    data: {
      result: { evaluations: EVALUATIONS, total: { cost: 1.5, count: 3 } },
    },
  });
});

afterEach(() => cleanup());

describe("usage breakdowns read the eval summary for the chosen workspace", () => {
  it("the cost breakdown drawer names the row's workspace in its header", async () => {
    render(
      <BreakDownDrawer
        open
        onClose={vi.fn()}
        currentTab="cost"
        selectedMonth={SELECTED_MONTH}
        selectedWorkspace={{ id: CHOSEN_WORKSPACE, name: "Research" }}
      />,
    );

    const params = await readRows();

    expect(mocks.request).toHaveBeenCalledExactlyOnceWith(...expectedRead);
    expect(params.success).toHaveBeenCalledExactlyOnceWith({
      rowData: EVALUATIONS,
      rowCount: 1,
    });
    // The header is for this read only; the tab keeps its own workspace.
    expect(mocks.request.defaults.headers.common["X-Workspace-Id"]).toBe(
      TAB_WORKSPACE,
    );
  });

  it("the single-workspace evaluations table names its workspace in its header", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <NoWorkspaceUsageTable
          currentTab="cost"
          selectedMonth={SELECTED_MONTH}
          workspaceId={CHOSEN_WORKSPACE}
        />
      </QueryClientProvider>,
    );

    const params = await readRows();

    expect(mocks.request).toHaveBeenCalledExactlyOnceWith(...expectedRead);
    expect(params.success).toHaveBeenCalledExactlyOnceWith({
      rowData: EVALUATIONS,
      rowCount: 1,
    });
    expect(mocks.request.defaults.headers.common["X-Workspace-Id"]).toBe(
      TAB_WORKSPACE,
    );
    // With an explicit workspace there is nothing to look up first.
    expect(mocks.request.get).not.toHaveBeenCalled();
  });
});
