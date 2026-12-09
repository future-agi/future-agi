// Side by side · the "N of M steps match" count reads the rows the steps
// table shows. With `Differences only` on, or a search in `Find in steps`,
// the table hides rows; the count used to keep reading every aligned row,
// so it said "8 of 12 steps match" above a table with one differing row.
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
import { afterEach, describe, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";
import { shownStepRows } from "../stepModel";
import { stepsMatchText } from "../workspaceModel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

// A mixed set of table rows: two matched rows, one differing row, and one
// step only one run took (folded).
const line = (text) => ({ text, step: { name: text } });
const stepCell = (text) => ({
  cell: { type: "step", step: { name: text }, subSteps: [] },
  lines: [line(text)],
});
const MIXED = {
  rows: [
    {
      row: {
        id: "m1",
        kind: "milestone",
        change: "same",
        cells: [
          stepCell("Look up the order").cell,
          stepCell("Look up the order").cell,
        ],
      },
      cells: [stepCell("Look up the order"), stepCell("Look up the order")],
    },
    {
      row: {
        id: "m2",
        kind: "milestone",
        change: "same",
        cells: [
          stepCell("Verify mailing address").cell,
          stepCell("Verify mailing address").cell,
        ],
      },
      cells: [
        stepCell("Verify mailing address"),
        stepCell("Verify mailing address"),
      ],
    },
    {
      row: {
        id: "m3",
        kind: "milestone",
        change: "changed",
        cells: [
          stepCell("Confirm invoice").cell,
          stepCell("Escalate missing invoice").cell,
        ],
      },
      cells: [
        stepCell("Confirm invoice"),
        stepCell("Escalate missing invoice"),
      ],
    },
    {
      row: {
        id: "g1",
        kind: "gap",
        change: "added",
        cells: [
          null,
          { type: "gap", count: 1, steps: [{ name: "Email the customer" }] },
        ],
      },
      cells: [
        { cell: null, lines: [] },
        {
          cell: { type: "gap", count: 1 },
          lines: [line("Email the customer")],
        },
      ],
    },
  ],
};
const countOf = (filters) =>
  stepsMatchText({ rows: shownStepRows(MIXED, filters).map((b) => b.row) });

describe("the step-match count reads the rows the table shows", () => {
  it("counts every row when nothing is filtered", () => {
    expect(shownStepRows(MIXED, { diffOnly: false, query: "" })).toHaveLength(
      4,
    );
    expect(countOf({ diffOnly: false, query: "" })).toBe(
      "4 of 7 steps match · 1 row differs · 1 only in one run (folded)",
    );
  });

  it("counts only the differing and folded rows under Differences only", () => {
    expect(
      shownStepRows(MIXED, { diffOnly: true, query: "" }).map((b) => b.row.id),
    ).toEqual(["m3", "g1"]);
    expect(countOf({ diffOnly: true, query: "" })).toBe(
      "0 of 3 steps match · 1 row differs · 1 only in one run (folded)",
    );
  });

  it("counts only the rows a search finds", () => {
    expect(
      shownStepRows(MIXED, { diffOnly: false, query: "mailing" }).map(
        (b) => b.row.id,
      ),
    ).toEqual(["m2"]);
    expect(countOf({ diffOnly: false, query: "mailing" })).toBe(
      "2 of 2 steps match",
    );
    expect(countOf({ diffOnly: false, query: "invoice" })).toBe(
      "0 of 2 steps match · 1 row differs",
    );
  });

  it("applies both filters together", () => {
    expect(
      shownStepRows(MIXED, { diffOnly: true, query: "mailing" }),
    ).toHaveLength(0);
    expect(
      shownStepRows(MIXED, { diffOnly: true, query: "customer" }).map(
        (b) => b.row.id,
      ),
    ).toEqual(["g1"]);
  });
});

// The whole screen, with the two-run SDK fixture of cha2-step-match: five
// rows, the first differs (2 steps a run), the other four match.
const DATASET = "c1b00000-0000-4000-8000-000000000001";
const ROW = {
  row_id: "c1b00000-0000-4000-8000-000000000002",
  label: "T1",
  n: 1,
  title: "Invoice follow-up",
  checks: [],
  cells: {},
};
const FIRST = ["Confirm invoice", "Escalate missing invoice"];
const SHARED = [
  "Read account references",
  "Verify mailing address",
  "Check prior invoice details",
  "Look up the order",
  "Record why the invoice was handled",
];
const sdkSteps = (first, i) =>
  [first, ...SHARED].map((name, j) => ({
    n: j + 1,
    id: `span-${i}-${j}`,
    trace_id: `trace-${i}`,
    type: j === 0 ? "unknown" : "tool",
    name,
    input: "Invoice reference",
    output: "Checked",
    status: "ok",
    error: null,
    ms: j === 0 ? 600 : 100,
  }));
const sdkLane = (i) => {
  const steps = sdkSteps(FIRST[i], i);
  return {
    run_id: `c1b00000-0000-4000-8000-00000000001${i}`,
    label: `#${i + 1}`,
    name: i ? "Escalation agent" : "Invoice agent",
    kind: "sdk",
    ran_row: true,
    selected_trial: 1,
    trials: [
      {
        trial: 1,
        outcome: "unknown",
        trace_id: `trace-${i}`,
        final_answer: "Done",
        scores: {
          completeness: { value: 0.9, passed: null, status: "assessed" },
        },
        checks: [{ key: "completeness", passed: null, score: 0.9 }],
        steps,
        story: steps.map((s) => ({ step_n: s.n, text: s.name })),
      },
    ],
  };
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
});

async function mountWorkspace({ diff = false } = {}) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    matches: [...query.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? 1440 >= +px : 1440 <= +px),
    ),
  }));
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
  const lanes = [sdkLane(0), sdkLane(1)];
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
    runs: lanes.map((l) => l.run_id).join(","),
    row: ROW.row_id,
    rail: "all",
    ...(diff ? { diff: "1" } : {}),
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
  await screen.findByText(/steps? match/);
}

/** The rendered step rows and how many of them read "=" (matched). */
const tableRows = () => [...document.querySelectorAll('[id^="tc-row-"]')];
const matchedRows = () =>
  tableRows().filter((row) =>
    [...row.querySelectorAll("span[aria-label]")].some(
      (m) => m.textContent === "=",
    ),
  );
/** The per-step `~` marks (8b16cf383d), apart from the row gutters. */
const stepMarks = () =>
  tableRows().flatMap((row) => [
    ...row.querySelectorAll(
      'span[aria-label="Differs from the baseline"], span[aria-label="Differs in another run"]',
    ),
  ]);
const matchText = () => {
  const legend = screen.getByTestId("tc-gutter-legend");
  return legend.parentElement.textContent.replace(legend.textContent, "");
};

describe("Side by side: the count beside the steps table", () => {
  it("reads every row when nothing is filtered", async () => {
    await mountWorkspace();
    expect(tableRows()).toHaveLength(5);
    expect(matchedRows()).toHaveLength(4);
    // 8b16cf383d: a step matches exactly when it shows no per-step `~`; the
    // differing row's milestone matches, only its first step differs.
    expect(matchText()).toBe("10 of 12 steps match · 1 row differs");
    expect(stepMarks()).toHaveLength(2);
  });

  it("reads only the differing row under Differences only", async () => {
    await mountWorkspace({ diff: true });
    expect(tableRows()).toHaveLength(1);
    expect(matchedRows()).toHaveLength(0);
    // 8b16cf383d: the same row, read step by step (2 marked of 4).
    expect(matchText()).toBe("2 of 4 steps match · 1 row differs");
    expect(stepMarks()).toHaveLength(2);
  });

  it("reads only the rows a search finds", async () => {
    await mountWorkspace();
    fireEvent.change(screen.getByRole("textbox", { name: "Find in steps" }), {
      target: { value: "mailing" },
    });
    expect(tableRows()).toHaveLength(1);
    expect(matchedRows()).toHaveLength(1);
    expect(matchText()).toBe("2 of 2 steps match");
  });

  it("hides the count while the search finds no row", async () => {
    await mountWorkspace();
    fireEvent.change(screen.getByRole("textbox", { name: "Find in steps" }), {
      target: { value: "nonmatching" },
    });
    expect(
      screen.getByText('No steps match "nonmatching".'),
    ).toBeInTheDocument();
    expect(tableRows()).toHaveLength(0);
    expect(
      screen.queryByText(/\d+ of \d+ steps? match/),
    ).not.toBeInTheDocument();
  });
});
