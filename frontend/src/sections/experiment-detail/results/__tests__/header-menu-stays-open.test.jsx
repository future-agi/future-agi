/* eslint-disable react/prop-types */
// The ⋮ menu of an evaluator column, opened while the page still loads, stays
// open. AG Grid builds every group header anew for a new list of columns, and
// the results page makes a new list with each answer that arrives.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import ResultsGrid from "../ResultsGrid";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1", name: "Tester" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));

const RUNS = [
  "061d3901-f278-4763-8199-922b7248e132",
  "161d3901-f278-4763-8199-922b7248e133",
];
const JUDGE = "a9caf794-4bea-483d-a1b5-848b21bd3a47";

// The Judge group as buildResultColumns makes it, in a new list each time.
const columns = (name, item) => [
  {
    groupId: JUDGE,
    headerName: name,
    headerGroupComponent: "resultGroupHeader",
    headerGroupComponentParams: {
      resultGroup: {
        key: JUDGE,
        kind: "eval",
        name,
        menuItems: [{ label: "Re-score this eval…", onClick: item }],
      },
    },
    children: RUNS.map((id) => ({
      colId: `${JUDGE}|${id}`,
      headerName: id,
      width: 200,
    })),
  },
];
const ROWS = [{ example_id: "781d923f-c94f-4a34-b43a-986b272e4426" }];
const CONTEXT = { runsById: {}, defsByKey: {} };

let client;
const page = (columnDefs, props) => (
  <QueryClientProvider client={client}>
    <div style={{ height: 800, width: 900 }}>
      <ResultsGrid
        runIds={RUNS}
        rows={ROWS}
        columnDefs={columnDefs}
        context={CONTEXT}
        rowHeight={48}
        {...props}
      />
    </div>
  </QueryClientProvider>
);
const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  axios.get.mockReset();
  // jsdom has no layout; give the grid a size so it draws its headers.
  const size = { clientWidth: 900, clientHeight: 800 };
  Object.entries(size).forEach(([name, value]) =>
    vi.spyOn(HTMLElement.prototype, name, "get").mockReturnValue(value),
  );
  vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
    function () {
      return this.parentElement;
    },
  );
});
afterEach(() => {
  client.clear();
  vi.restoreAllMocks();
});

describe("The menu of an evaluator column", () => {
  it("stays open while the page's answers arrive, then shows them", async () => {
    const pick = vi.fn();
    const { rerender } = render(page(columns("Judge", pick)));
    fireEvent.click(await screen.findByRole("button", { name: "Judge menu" }));
    await screen.findByRole("menu");

    rerender(page(columns("Judge v2", pick)));
    await settle();
    expect(screen.getByRole("menu")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Re-score this eval…"));
    expect(pick).toHaveBeenCalledTimes(1);
    // Closed: the grid takes the columns that came meanwhile.
    await screen.findByText("Judge v2");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
  });

  it("takes new columns at once while no menu is open", async () => {
    const { rerender } = render(page(columns("Judge")));
    await screen.findByText("Judge");
    rerender(page(columns("Judge v2")));
    await screen.findByText("Judge v2");
  });

  it("is not built anew when nothing changed in an experiment of two runs", async () => {
    // Two runs of an experiment have the column Human preference as well
    // (PairwisePreferenceView).
    axios.get.mockResolvedValue({
      data: {
        a_wins: 0,
        b_wins: 0,
        ties: 0,
        rows_reviewed: 0,
        rows_total: 1,
        mine: {},
      },
    });
    const defs = columns("Judge");
    const { rerender } = render(page(defs, { experimentId: "exp-1" }));
    await screen.findByText(/reviewed 0 of 1/);
    await settle();
    const button = screen.getByRole("button", { name: "Judge menu" });
    rerender(page(defs, { experimentId: "exp-1", loading: false }));
    await settle();
    expect(screen.getByRole("button", { name: "Judge menu" })).toBe(button);
  });
});
