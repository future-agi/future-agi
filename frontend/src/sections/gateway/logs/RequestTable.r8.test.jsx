import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import RequestTable from "./RequestTable";
import { BUILTIN_COLUMNS } from "./columns/columnModel";
import { GATEWAY_COLUMNS } from "./columns/gatewayColumns";
import { mountedGrids } from "./__tests__/fakeAgGrid";
import { CELL_PADDING_PX, columnOf } from "./__tests__/gridFit";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));
// The Run column is measured with its link, as the routed Runs pages take it.
// RunLink.test covers a hidden Runs page (shell/page-status.js).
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

// D2: an empty list is an icon tile, one line, and one primary action in the
// tile. With no requests at all, that action sends the user to send one.
describe("Logs empty state", () => {
  it("offers one action, Send a first request, when there are no requests", async () => {
    const user = userEvent.setup();
    render(<RequestTable {...props} />);
    expect(screen.getByText("No requests yet")).toBeInTheDocument();
    const buttons = screen.getAllByRole("button");
    expect(buttons.map((b) => b.textContent)).toEqual(["Send a first request"]);
    await user.click(
      screen.getByRole("button", { name: "Send a first request" }),
    );
    expect(window.location.pathname).toBe("/dashboard/gateway");
  });

  it("offers only Clear filters when filters match nothing", () => {
    render(<RequestTable {...props} filters={{ model: "zzz" }} />);
    expect(screen.getByText("No matching requests")).toBeInTheDocument();
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Clear filters",
    ]);
  });
});

// gridFit measures the dated value at 134 px for a prior year. Allow 36 px
// for the "Run · " prefix and 118 px for the unchanged copy action.
const DATED_RUN_PX = 170;

const COPY_RUN_REFERENCE_PX = 118;

describe("Logs Run column", () => {
  it("is wide enough to show Open run and Copy run reference whole", () => {
    const priorYear = new Date().getFullYear() - 1;
    const runStartedAt = new Date(priorYear, 10, 30, 23, 59);

    list.state = {
      ...list.state,
      data: {
        results: [{ id: "a", agent_run_id: "run-checkout-a1" }],
        count: 1,
      },
    };
    render(
      <RequestTable
        {...props}
        columns={[BUILTIN_COLUMNS[0], ...GATEWAY_COLUMNS]}
        runMetadataById={
          new Map([
            ["run-checkout-a1", { startedAt: runStartedAt.toISOString() }],
          ])
        }
      />,
    );
    const [grid] = mountedGrids();
    const run = columnOf(grid, "gateway:agentRunId");
    expect(run.minWidth).toBeGreaterThanOrEqual(
      DATED_RUN_PX + 8 + COPY_RUN_REFERENCE_PX + CELL_PADDING_PX,
    );
    const cell = within(screen.getByTestId("ag-grid"));
    expect(
      cell.getByRole("link", {
        name: `Run · Nov 30, ${priorYear}, 11:59 PM`,
      }),
    ).toBeInTheDocument();

    expect(
      cell.getByRole("button", { name: "Copy run reference" }),
    ).toBeInTheDocument();
  });
});
