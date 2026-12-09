import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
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
import { afterEach, describe, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const DATASET = "241c0000-0000-4000-8000-000000000001";
const ROW = {
  row_id: "241c0000-0000-4000-8000-000000000002",
  label: "T1",
  n: 1,
  title: "Where is my parcel?",
  checks: [],
  cells: {},
};
const NO_TRACE =
  "An upstream span was excluded by the recorded export policy; refer to the original execution for more information.";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

const observers = new Set();
function simulateResize(element) {
  act(() => {
    observers.forEach(({ targets, callback }) => {
      if (targets.has(element)) callback([{ target: element }]);
    });
  });
}

const step = (n, name, laneIndex) => ({
  n,
  id: `span-${laneIndex}-${n}`,
  trace_id: `trace-${laneIndex}`,
  type: "tool_call",
  name,
  output: "In transit",
});

async function mount({ width }) {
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
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        this.callback = callback;
        this.targets = new Set();
      }

      observe(target) {
        this.targets.add(target);
        observers.add(this);
      }

      disconnect() {
        observers.delete(this);
      }
    },
  );
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: vi.fn(),
  });
  const runs = [0, 1, 2].map((i) => ({
    run_id: `241c0000-0000-4000-8000-00000000001${i}`,
    label: `#${i + 1}`,
    name: `Run ${i + 1}`,
    kind: "sdk",
  }));
  // Lane 1 has no trace (a long reason in its header); lane 3 took an extra
  // step, so the aligned rows hold a gap row only lane 3 fills.
  const stepsOf = [
    [],
    [step(1, "Track parcel", 1)],
    [step(1, "Track parcel", 2), step(2, "Email the customer", 2)],
  ];
  get.mockImplementation(async (url) => {
    if (url.endsWith("/task-compare/review/")) return reply({ rows: {} });
    if (url.endsWith("/task-compare/"))
      return reply({
        row: ROW,
        lanes: runs.map((run, i) => ({
          ...run,
          ran_row: true,
          selected_trial: 1,
          trials: [
            {
              trial: 1,
              outcome: i === 0 ? "unknown" : "pass",
              final_answer: "In transit",
              ...(i === 0 && { no_trace_reason: NO_TRACE }),
              steps: stepsOf[i],
            },
          ],
        })),
      });
    if (url.endsWith("/runs/"))
      return reply({
        results: runs,
        count: runs.length,
        offset: 0,
        has_more: false,
      });
    if (url.endsWith("/results/"))
      return reply({
        rows: [ROW],
        total: 1,
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    if (url.endsWith("/results/analysis/")) return reply({ root_causes: [] });
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    throw new Error(`Unexpected GET: ${url}`);
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const search = new URLSearchParams({
    runs: runs.map((r) => r.run_id).join(","),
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
  await screen.findByRole("region", { name: "Summary" });
  const scroller = screen
    .getByRole("region", { name: "Runs" })
    .querySelector("[data-lanes-scroller]");
  return { scroller, client };
}

function setScrollerSize(scroller, clientWidth, scrollWidth = clientWidth) {
  Object.defineProperties(scroller, {
    clientWidth: { configurable: true, value: clientWidth },
    scrollWidth: { configurable: true, value: scrollWidth },
  });
  simulateResize(scroller);
}

const collapsed = (el) => {
  const style = getComputedStyle(el);
  return (
    style.overflow === "hidden" &&
    ["0", "0px"].includes(style.height) &&
    ["0", "0px"].includes(style.paddingTop) &&
    ["0", "0px"].includes(style.paddingBottom)
  );
};

// Every grid cell of one lane page: its header track, its step cells and the
// difference gutter in front of it.
const laneCells = (scroller, index) => [
  ...scroller.querySelectorAll(`[data-lane-page="${index}"]`),
];

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete HTMLElement.prototype.scrollIntoView;
  observers.clear();
  get.mockReset();
});

describe("phone Steps rows follow the lane on screen", () => {
  it("sizes header and step rows from the active lane only at 390 px", async () => {
    const { scroller } = await mount({ width: 390 });
    setScrollerSize(scroller, 342, 342 * 3);
    const tracks = scroller.querySelectorAll("[data-lane-track]");
    expect(within(tracks[0]).getByText(/No trace/)).toBeTruthy();
    // Lane 1 is on screen: its long reason sets the header height.
    expect(collapsed(tracks[0])).toBe(false);
    expect(collapsed(tracks[1])).toBe(true);
    expect(collapsed(tracks[2])).toBe(true);
    const rows = [...scroller.querySelectorAll("[data-oneview-row]")];
    expect(rows.length).toBeGreaterThan(1);
    for (const index of [1, 2]) {
      const cells = laneCells(scroller, index).filter((el) =>
        rows.includes(el.parentElement),
      );
      expect(cells.length).toBeGreaterThan(0);
      expect(cells.every(collapsed)).toBe(true);
    }
    // The gutters in front of the hidden lanes do not hold a row open.
    for (const row of rows) {
      const kids = [...row.children];
      const hiddenGutters = [kids[1], kids[3]];
      expect(hiddenGutters.every(collapsed)).toBe(true);
    }

    const pager = screen.getByRole("group", { name: "Steps lanes" });
    fireEvent.keyDown(pager, { key: "End" });
    expect(within(pager).getByText("Lane 3 of 3")).toBeTruthy();
    expect(collapsed(tracks[0])).toBe(true);
    expect(collapsed(tracks[2])).toBe(false);
    const lane3 = laneCells(scroller, 2).filter((el) =>
      rows.includes(el.parentElement),
    );
    expect(lane3.some(collapsed)).toBe(false);
    expect(within(scroller).getByText(/^Only in .* · 1 step/)).toBeTruthy();
    expect(laneCells(scroller, 0).every(collapsed)).toBe(true);
  });

  it("keeps every lane at its own height on desktop", async () => {
    const { scroller } = await mount({ width: 1440 });
    const tracks = [...scroller.querySelectorAll("[data-lane-track]")];
    expect(tracks).toHaveLength(3);
    expect(tracks.some(collapsed)).toBe(false);
    const rows = [...scroller.querySelectorAll("[data-oneview-row]")];
    expect(rows.length).toBeGreaterThan(1);
    expect(rows.flatMap((row) => [...row.children]).some(collapsed)).toBe(
      false,
    );
    expect(scroller.querySelector("[inert]")).toBeNull();
  });
});
