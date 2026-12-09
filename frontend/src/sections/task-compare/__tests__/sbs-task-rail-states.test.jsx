// Side by side · the task rail's load always ends. It shows the tasks, or
// says there are none yet (with the next step), or says the read failed
// (with Retry). A rail that only ever shows skeletons and "All tasks (0)"
// is the bug this file pins: a matrix read that is disabled or failed was
// treated as loading forever.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";
import TaskRail, { RAIL_WIDTH } from "../TaskRail";
import { railStatusOf } from "../workspaceModel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });
const EMPTY = "No tasks to compare yet";
const NEXT =
  "Run an experiment on this dataset, then its tasks show up here to compare.";
const FAILED = "Couldn't load tasks";

const RUN_A = { run_id: "run-a", label: "#1A", name: "Invoice agent" };
const RUN_B = { run_id: "run-b", label: "#1B", name: "Escalation agent" };
const ROWS = [
  { row_id: "row-1", label: "T1", title: "Invoice follow-up", cells: {} },
  { row_id: "row-2", label: "T2", title: "Refund request", cells: {} },
];
const SETS = { all: ["row-1", "row-2"] };

const railProps = (over = {}) => ({
  rows: ROWS,
  sets: SETS,
  rail: "all",
  onRail: vi.fn(),
  onSelectRow: vi.fn(),
  runs: [RUN_A, RUN_B],
  laneIds: [RUN_A.run_id, RUN_B.run_id],
  width: RAIL_WIDTH,
  onCollapse: vi.fn(),
  ...over,
});
const mountRail = (props) =>
  render(
    <ThemeProvider theme={theme}>
      <TaskRail {...props} />
    </ThemeProvider>,
  );
const rail = () => screen.getByRole("navigation", { name: "Tasks" });

const stubWidth = (width) =>
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? width >= +px : width <= +px),
    ),
  }));

beforeEach(() => {
  stubWidth(1440);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
});

describe("the task rail ends every load", () => {
  it("shows skeletons while loading, then the tasks", () => {
    const view = mountRail(
      railProps({ status: "loading", rows: [], sets: null }),
    );
    expect(
      within(rail()).getByRole("status", { name: "Loading tasks" }),
    ).toBeInTheDocument();
    expect(within(rail()).queryByText(/\(0\)/)).not.toBeInTheDocument();
    expect(within(rail()).queryByText(EMPTY)).not.toBeInTheDocument();
    expect(within(rail()).queryByText(FAILED)).not.toBeInTheDocument();

    view.rerender(
      <ThemeProvider theme={theme}>
        <TaskRail {...railProps({ status: "ready" })} />
      </ThemeProvider>,
    );
    expect(
      within(rail()).queryByRole("status", { name: "Loading tasks" }),
    ).not.toBeInTheDocument();
    expect(
      within(rail()).getByRole("button", { name: "All tasks (2)" }),
    ).toBeInTheDocument();
    expect(within(rail()).getByText("Invoice follow-up")).toBeInTheDocument();
    expect(within(rail()).getByText("Refund request")).toBeInTheDocument();
  });

  it("says there are no tasks yet, with the next step, when the comparison has none", () => {
    mountRail(railProps({ status: "empty", rows: [], sets: { all: [] } }));
    expect(within(rail()).getByText(EMPTY)).toBeInTheDocument();
    expect(within(rail()).getByText(NEXT)).toBeInTheDocument();
    expect(
      within(rail()).queryByRole("status", { name: "Loading tasks" }),
    ).not.toBeInTheDocument();
    expect(
      within(rail()).queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });

  it("reads an answer with no rows as empty, never as a filter that hides tasks", () => {
    mountRail(railProps({ status: "ready", rows: [], sets: { all: [] } }));
    expect(within(rail()).getByText(EMPTY)).toBeInTheDocument();
    expect(
      within(rail()).queryByText('No tasks match "All".'),
    ).not.toBeInTheDocument();
  });

  it("says the read failed and retries it", () => {
    const onRetry = vi.fn();
    mountRail(railProps({ status: "error", rows: [], sets: null, onRetry }));
    const alert = within(rail()).getByRole("alert");
    expect(within(alert).getByText(FAILED)).toBeInTheDocument();
    expect(
      within(rail()).queryByRole("status", { name: "Loading tasks" }),
    ).not.toBeInTheDocument();
    expect(within(rail()).queryByText(/\(0\)/)).not.toBeInTheDocument();
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("shows the same states in the phone task list", () => {
    stubWidth(390);
    const onRetry = vi.fn();
    mountRail(
      railProps({
        status: "error",
        rows: [],
        sets: null,
        onRetry,
        phone: true,
        drawerOpen: true,
      }),
    );
    const dialog = screen.getByRole("dialog", { name: "Tasks" });
    expect(within(dialog).getByText(FAILED)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });
});

describe("the rail's status comes from both reads", () => {
  const q = (over = {}) => ({
    data: undefined,
    isError: false,
    isLoading: false,
    isFetching: false,
    ...over,
  });
  it("is loading only while a read is in flight", () => {
    expect(
      railStatusOf({
        runsQ: q({ isLoading: true, isFetching: true }),
        matrixQ: q(),
      }),
    ).toBe("loading");
    expect(
      railStatusOf({
        runsQ: q({ data: {} }),
        matrixQ: q({ isLoading: true, isFetching: true }),
      }),
    ).toBe("loading");
  });
  it("is loading, never empty, while a read waits offline", () => {
    expect(railStatusOf({ runsQ: q({ isPaused: true }), matrixQ: q() })).toBe(
      "loading",
    );
    expect(
      railStatusOf({ runsQ: q({ data: {} }), matrixQ: q({ isPaused: true }) }),
    ).toBe("loading");
  });
  it("is empty when the matrix read can never run (no runs to compare)", () => {
    expect(railStatusOf({ runsQ: q({ data: {} }), matrixQ: q() })).toBe(
      "empty",
    );
  });
  it("is empty when the matrix answers with no rows", () => {
    expect(
      railStatusOf({
        runsQ: q({ data: {} }),
        matrixQ: q({ data: { rows: [] } }),
      }),
    ).toBe("empty");
  });
  it("is an error when either read fails", () => {
    expect(railStatusOf({ runsQ: q({ isError: true }), matrixQ: q() })).toBe(
      "error",
    );
    expect(
      railStatusOf({ runsQ: q({ data: {} }), matrixQ: q({ isError: true }) }),
    ).toBe("error");
  });
  it("is ready with rows, even while it refetches", () => {
    const data = { rows: [ROWS[0]] };
    expect(railStatusOf({ runsQ: q({ data: {} }), matrixQ: q({ data }) })).toBe(
      "ready",
    );
    expect(
      railStatusOf({
        runsQ: q({ data: {} }),
        matrixQ: q({ data, isFetching: true }),
      }),
    ).toBe("ready");
  });
});

// The whole screen: the matrix read fails, the rail says so, Retry loads it.
const DATASET = "c1b00000-0000-4000-8000-000000000001";
const ROW = {
  row_id: "c1b00000-0000-4000-8000-000000000002",
  label: "T1",
  n: 1,
  title: "Invoice follow-up",
  checks: [],
  cells: {},
};
const steps = (i) =>
  ["Read account references", "Verify mailing address"].map((name, j) => ({
    n: j + 1,
    id: `span-${i}-${j}`,
    trace_id: `trace-${i}`,
    type: "tool",
    name,
    input: "Invoice reference",
    output: "Checked",
    status: "ok",
    error: null,
    ms: 100,
  }));
const lane = (i) => ({
  run_id: `c1b00000-0000-4000-8000-00000000001${i}`,
  label: `#${i + 1}`,
  name: i ? "Escalation agent" : "Invoice agent",
  kind: "sdk",
  ran_row: true,
  selected_trial: 1,
  trials: [
    {
      trial: 1,
      outcome: "pass",
      trace_id: `trace-${i}`,
      final_answer: "Done",
      checks: [],
      steps: steps(i),
      story: steps(i).map((s) => ({ step_n: s.n, text: s.name })),
    },
  ],
});

async function mountWorkspace({ matrix }) {
  stubWidth(1440);
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      disconnect() {}
    },
  );
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: vi.fn(),
  });
  const lanes = [lane(0), lane(1)];
  const runs = lanes.map(({ run_id, label, name, kind }) => ({
    run_id,
    label,
    name,
    kind,
  }));
  get.mockImplementation(async (url) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/")) return reply({ row: ROW, lanes });
    if (url.endsWith("/runs/"))
      return reply({
        results: runs,
        count: runs.length,
        offset: 0,
        has_more: false,
      });
    if (url.endsWith("/results/")) return matrix();
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected GET: ${url}`);
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const search = new URLSearchParams({
    runs: lanes.map((l) => l.run_id).join(","),
    row: ROW.row_id,
    rail: "all",
  });
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={{ user: { name: "Reviewer" } }}>
          <SnackbarProvider>
            <MemoryRouter
              initialEntries={[
                `/dashboard/develop/${DATASET}/compare/tasks?${search}`,
              ]}
            >
              <TaskCompareWorkspace datasetId={DATASET} />
            </MemoryRouter>
          </SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  await within(screen.getByRole("banner")).findByText(ROW.title);
}

describe("the Side by side screen's task rail", () => {
  it("says a failed task read failed, and Retry shows the tasks", async () => {
    let fail = true;
    await mountWorkspace({
      matrix: async () => {
        if (fail) throw new Error("The server didn't answer");
        return reply({
          rows: [ROW],
          total: 1,
          pagination: { page: 0, has_more: false },
          scope: { complete: true },
        });
      },
    });
    const alert = await within(rail()).findByRole("alert");
    expect(within(alert).getByText(FAILED)).toBeInTheDocument();
    expect(
      within(rail()).queryByRole("status", { name: "Loading tasks" }),
    ).not.toBeInTheDocument();
    fail = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(
      await within(rail()).findByRole("button", { name: "All tasks (1)" }),
    ).toBeInTheDocument();
    expect(
      within(rail()).getByText(ROW.title).closest("button"),
    ).toHaveAttribute("data-row-label", ROW.label);
    expect(within(rail()).queryByText(FAILED)).not.toBeInTheDocument();
  });

  it("says there are no tasks yet when the comparison has none", async () => {
    await mountWorkspace({
      matrix: async () =>
        reply({
          rows: [],
          total: 0,
          pagination: { page: 0, has_more: false },
          scope: { complete: true },
        }),
    });
    expect(await within(rail()).findByText(EMPTY)).toBeInTheDocument();
    expect(within(rail()).getByText(NEXT)).toBeInTheDocument();
    expect(
      within(rail()).queryByRole("status", { name: "Loading tasks" }),
    ).not.toBeInTheDocument();
  });
});
