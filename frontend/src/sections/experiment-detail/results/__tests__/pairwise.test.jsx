import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import { getContractedApiMethods } from "src/api/contracts/api-surface";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import axios from "src/utils/axios";
import ResultsGrid from "../ResultsGrid";

const identity = vi.hoisted(() => ({ userId: "me", workspaceId: "workspace-1" }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: identity.userId } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: identity.workspaceId }),
}));
// Keep AgGridReact and its native keyboard listeners real. Only supply the
// layout measurements jsdom lacks; focusing a mocked renderer misses Space.
const counts = { a_wins: 4, b_wins: 2, ties: 1, rows_reviewed: 6, rows_total: 9 };
const gridProps = { experimentId: "experiment-1", columnDefs: [] };
const url = "/model-hub/experiments/v2/experiment-1/pairwise/";
const template = "/model-hub/experiments/v2/{experiment_id}/pairwise/";
const button = (name) => screen.getByRole("button", { name });
const pressed = (name) => button(name).getAttribute("aria-pressed");
let client, invalidate, mine, grid, onOpenRow, onSelectionChanged;
function tree(loaded = true, row = "row-1", runIds = ["run-a", "run-b"]) {
  return (
    <QueryClientProvider client={client}>
      {loaded && (
        <div style={{ height: 400, width: 1200 }}>
          <ResultsGrid
            {...gridProps}
            ref={grid}
            runIds={runIds}
            rows={[{ example_id: row }]}
            onOpenRow={onOpenRow}
            onSelectionChanged={onSelectionChanged}
          />
        </div>
      )}
    </QueryClientProvider>
  );
}
async function ready() {
  await waitFor(() => expect(button("Prefer A")).toBeEnabled());
}
async function tabToChoice(user, winner) {
  act(() => grid.current.api.setFocusedCell(0, "pairwise"));
  expect(button("Prefer A").closest(".ag-cell")).toHaveFocus();
  await user.tab();
  expect(button("Prefer A")).toHaveFocus();
  if (winner === "a") return;
  await user.tab();
  expect(button("Tie")).toHaveFocus();
  if (winner === "tie") return;
  await user.tab();
  expect(button("Prefer B")).toHaveFocus();
}
beforeEach(() => {
  identity.userId = "me";
  identity.workspaceId = "workspace-1";
  mine = {};
  grid = React.createRef();
  onOpenRow = vi.fn();
  onSelectionChanged = vi.fn();
  for (const [key, size] of Object.entries({
    clientWidth: 1200,
    clientHeight: 400,
  })) {
    vi.spyOn(HTMLElement.prototype, key, "get").mockReturnValue(size);
  }
  vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
    function () {
      return this.parentElement;
    },
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    x: 0,
    y: 0,
    top: 0,
    left: 0,
    right: 1200,
    bottom: 400,
    width: 1200,
    height: 400,
    toJSON: () => ({}),
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  invalidate = vi.spyOn(client, "invalidateQueries");
  vi.spyOn(axios, "get").mockImplementation(async () => ({
    data: { ...counts, mine: { ...mine } },
  }));
  vi.spyOn(axios, "post").mockImplementation(async (_, { row_id, winner }) => {
    mine[row_id] = winner;
    return { status: 204 };
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
});
it("requires the generated summary schema and API registry to be composed", () => {
  expect(getContractedApiMethods(template)).toEqual(["post"]);
  expect(getContractedApiMethods(`${template}summary/`)).toEqual(["get"]);
  const schema =
    OPENAPI_CONTRACT.endpoints[`${template}summary/`].get.responses[200];
  expect(schema.required).toEqual([
    "a_wins",
    "b_wins",
    "ties",
    "rows_reviewed",
    "rows_total",
    "mine",
  ]);
  expect(schema.properties.mine).toEqual({
    title: "Mine",
    type: "object",
    additionalProperties: { type: "string", enum: ["a", "b", "tie"] },
  });
});
it.each([
  ["a", "Prefer A", "{Enter}"],
  ["tie", "Tie", "{Enter}"],
  ["b", "Prefer B", "{Enter}"],
  ["a", "Prefer A", " "],
  ["tie", "Tie", " "],
  ["b", "Prefer B", " "],
])(
  "saves %s with %s using %s without selecting or opening the row",
  async (winner, label, key) => {
    const user = userEvent.setup();
    render(tree());
    await ready();
    expect(
      screen.getByText("A wins 4 · B wins 2 · ties 1 · reviewed 6 of 9"),
    ).toHaveAttribute("role", "status");
    expect(screen.getByText("A: run-a · B: run-b")).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith(
      `${url}summary/?run_a=run-a&run_b=run-b`,
      { signal: expect.any(AbortSignal) },
    );
    expect(pressed(label)).toBe("false");
    await tabToChoice(user, winner);
    onSelectionChanged.mockClear();
    await user.keyboard(key);
    await waitFor(() => expect(pressed(label)).toBe("true"));
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(url, {
      run_a: "run-a",
      run_b: "run-b",
      row_id: "row-1",
      winner,
    });
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["pairwise", "me", "workspace-1", "experiment-1", "run-a", "run-b"],
    });
    expect(grid.current.api.getSelectedRows()).toEqual([]);
    expect(onSelectionChanged).not.toHaveBeenCalled();
    expect(onOpenRow).not.toHaveBeenCalled();
  },
);
it("keeps cell shortcuts and lets Tab leave both ends of the preference controls", async () => {
  const user = userEvent.setup();
  render(tree());
  await ready();
  act(() => grid.current.api.setFocusedCell(0, "pairwise"));
  const cell = button("Prefer A").closest(".ag-cell");
  const suppress = grid.current.api.getColumn("pairwise").getColDef()
    .suppressKeyboardEvent;
  for (const key of ["x", "Enter", " "]) {
    expect(suppress({ event: { key, target: cell } })).toBe(true);
  }
  expect(suppress({ event: { key: "ArrowLeft", target: cell } })).toBe(false);
  await tabToChoice(user, "b");
  await user.tab({ shift: true });
  expect(button("Tie")).toHaveFocus();
  await user.tab({ shift: true });
  expect(button("Prefer A")).toHaveFocus();
  await user.tab({ shift: true });
  expect(document.activeElement.closest(".ag-cell")?.getAttribute("col-id")).toBe(
    "ag-Grid-SelectionColumn",
  );
  await tabToChoice(user, "b");
  await user.tab();
  expect(button("Prefer B")).not.toHaveFocus();
  expect(axios.post).not.toHaveBeenCalled();
  expect(grid.current.api.getSelectedRows()).toEqual([]);
  expect(onOpenRow).not.toHaveBeenCalled();
});
it("restores saved choices through uncached filter and sort navigation and a new cache", async () => {
  const user = userEvent.setup();
  const view = render(tree());
  await ready();
  await tabToChoice(user, "a");
  await user.keyboard("{Enter}");
  await waitFor(() => expect(pressed("Prefer A")).toBe("true"));
  // Results removes the grid while an uncached filter/sort is loading.
  view.rerender(tree(false));
  view.rerender(tree(true, "row-2"));
  await ready();
  expect(pressed("Prefer A")).toBe("false");
  view.rerender(tree(false));
  view.rerender(tree());
  await ready();
  expect(pressed("Prefer A")).toBe("true");
  view.unmount();
  client.clear();
  render(tree());
  await ready();
  expect(pressed("Prefer A")).toBe("true");
  expect(axios.post).toHaveBeenCalledTimes(1);
});
it.each(["reviewer", "workspace", "ordered pair"])(
  "isolates choices when the %s changes",
  async (scope) => {
    mine = { "row-1": "a" };
    const view = render(tree());
    await ready();
    expect(pressed("Prefer A")).toBe("true");
    mine = {};
    if (scope === "reviewer") identity.userId = "another-reviewer";
    if (scope === "workspace") identity.workspaceId = "another-workspace";
    const runs =
      scope === "ordered pair" ? ["run-b", "run-a"] : ["run-a", "run-b"];
    view.rerender(tree(true, "row-1", runs));
    await ready();
    await waitFor(() => expect(pressed("Prefer A")).toBe("false"));
    expect(
      client.getQueryData([
        "pairwise", "me", "workspace-1", "experiment-1", "run-a", "run-b",
      ]).mine,
    ).toEqual({ "row-1": "a" });
  },
);
it.each([0, 1, 3])("does not offer pairwise controls for %i runs", (count) => {
  render(tree(true, "row-1", ["run-a", "run-b", "run-c"].slice(0, count)));
  expect(screen.queryByRole("button", { name: "Prefer A" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Tie" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Prefer B" })).toBeNull();
  expect(screen.queryByText(/^A wins /)).toBeNull();
  expect(axios.get.mock.calls).toEqual([]);
  expect(axios.post.mock.calls).toEqual([]);
});
