import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestTable from "./RequestTable";
import { BUILTIN_COLUMNS } from "./columns/columnModel";
import { GATEWAY_COLUMNS } from "./columns/gatewayColumns";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
// These tests cover run links as the routed Runs pages take them. RunLink.test
// covers a hidden Runs page (shell/page-status.js), as in this build.
vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

const list = vi.hoisted(() => ({
  state: {
    data: { results: [], count: 0 },
    isLoading: false,
    isFetching: false,
    error: null,
    refetch: () => {},
  },
}));
vi.mock("./hooks/useRequestLogs", () => ({ default: () => list.state }));

const props = {
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
};

afterEach(() => {
  vi.clearAllMocks();
  window.history.pushState({}, "", "/");
});

// With only ids available, the links remain usable without reading opaque
// references aloud. Their destinations still distinguish the runs.
describe("Logs Run column labels", () => {
  it("keeps the right run destination when neutral accessible names are identical", () => {
    const at = (h, m, s) => new Date(2026, 10, 20, h, m, s).toISOString();
    list.state = {
      ...list.state,
      data: {
        results: [
          { id: "c", agent_run_id: "run-b", started_at: at(11, 5, 9) },
          { id: "b", agent_run_id: "run-a", started_at: at(10, 0, 30) },
          { id: "a", agent_run_id: "run-a", started_at: at(10, 0, 3) },
        ],
        count: 3,
      },
    };
    render(
      <RequestTable
        {...props}
        columns={[BUILTIN_COLUMNS[0], ...GATEWAY_COLUMNS]}
      />,
    );
    const grid = within(screen.getByTestId("ag-grid"));

    const links = grid.getAllByRole("link", { name: "Open run (unnamed)" });
    expect(links.map((link) => link.getAttribute("href"))).toEqual([
      "/dashboard/gateway/runs/run-b",
      "/dashboard/gateway/runs/run-a",
      "/dashboard/gateway/runs/run-a",
    ]);

    expect(grid.queryByRole("link", { name: "Open run" })).toBeNull();
  });

  it("does not retain a reference as an observed name when a real name arrives later", () => {
    const row = { id: "a", agent_run_id: "run-a", agent_run_name: " run-a " };
    const columns = [BUILTIN_COLUMNS[0], ...GATEWAY_COLUMNS];
    list.state.data = { results: [row], count: 1 };
    const { rerender } = render(<RequestTable {...props} columns={columns} />);
    const grid = within(screen.getByTestId("ag-grid"));
    expect(
      grid.getByRole("link", { name: "Open run (unnamed)" }),
    ).not.toHaveAttribute("title");

    list.state.data = {
      results: [{ ...row, agent_run_name: "Checkout review" }],
      count: 1,
    };
    rerender(
      <RequestTable {...props} columns={columns} filters={{ page: "2" }} />,
    );
    expect(grid.getByRole("link", { name: "Checkout review" })).toHaveAttribute(
      "href",
      "/dashboard/gateway/runs/run-a",
    );
  });
});
