// Side by side · a step that differs is never marked "=". Two SDK runs (both
// scored) take six steps; only the first differs ("Confirm invoice" vs
// "Escalate missing invoice"). The SDK records it as a custom span, so it
// rides along with the next action as a model step: the row that holds it,
// the "N of M steps match" count and the toolbar must all say it differs.
import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, describe, expect, it, vi } from "vitest";
import { alignLanes, toLaneSteps } from "src/sections/common/Align/milestones";
import TaskCompareWorkspace from "../TaskCompareWorkspace";
import { changeOf } from "../StepsView";
import { stepsMatchText } from "../workspaceModel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const DATASET = "c1b00000-0000-4000-8000-000000000001";
const ROW = {
  row_id: "c1b00000-0000-4000-8000-000000000002",
  label: "T1",
  n: 1,
  title: "Invoice follow-up",
  checks: [],
  cells: {},
};
const SAME = "Same as the baseline";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

const FIRST = ["Confirm invoice", "Escalate missing invoice"];
const SHARED = [
  "Read account references",
  "Verify mailing address",
  "Check prior invoice details",
  "Look up the order",
  "Record why the invoice was handled",
];
// The steps as the server sends them for an SDK trace: the first span has no
// span kind (`unknown`), the rest are tool spans. Input and output are equal
// on both sides; only the first step's name differs.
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
const sdkLane = (i, { first = FIRST[i], score }) => {
  const steps = sdkSteps(first, i);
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
          completeness: { value: score, passed: null, status: "assessed" },
        },
        checks: [{ key: "completeness", passed: null, score }],
        steps,
        story: steps.map((s) => ({ step_n: s.n, text: s.name })),
      },
    ],
  };
};
const laneOf = (wire) => ({
  id: wire.run_id,
  label: wire.label,
  steps: toLaneSteps(wire.trials[0].steps, { runKind: wire.kind }),
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
});

async function mountWorkspace(lanes) {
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

/** Each rendered step row with its lane texts and its gutter mark. */
const STEP_MARKS = ["Differs from the baseline", "Differs in another run"];
const stepRows = () =>
  [...document.querySelectorAll('[id^="tc-row-"]')].map((row) => ({
    id: row.id,
    text: row.textContent,
    // The row's gutter marks; the per-step `~` marks (8b16cf383d) apart.
    marks: [...row.querySelectorAll("span[aria-label]")]
      .filter((m) => !STEP_MARKS.includes(m.getAttribute("aria-label")))
      .map((m) => ({
        label: m.getAttribute("aria-label"),
        glyph: m.textContent,
      })),
    stepMarks: [...row.querySelectorAll("span[aria-label]")]
      .filter((m) => STEP_MARKS.includes(m.getAttribute("aria-label")))
      .map((m) => m.closest("[data-step-n]")?.textContent ?? ""),
  }));
/** The footer count, without the gutter legend before it. */
const matchText = () => {
  const legend = screen.getByTestId("tc-gutter-legend");
  return legend.parentElement.textContent.replace(legend.textContent, "");
};
const toolbar = () => screen.getByTestId("tc-toolbar").textContent;

describe("the step matcher reads each step's name, input and output", () => {
  it("never pairs a differing first step as the same", () => {
    const align = alignLanes(laneOf(sdkLane(0, { score: 0.9 })), [
      laneOf(sdkLane(1, { score: 0.25 })),
    ]);
    const holding = align.rows.find((r) =>
      r.cells.some(
        (c) =>
          c?.type === "step" &&
          [c.step, ...c.subSteps].some((s) => s.name === FIRST[1]),
      ),
    );
    expect(holding).toBeTruthy();
    expect(holding.change).not.toBe("same");
    expect(changeOf(holding, 1)).not.toBe("same");
    // The other rows stay matched.
    expect(
      align.rows.filter((r) => r !== holding).map((r) => r.change),
    ).toEqual(["same", "same", "same", "same"]);
    // 8b16cf383d: only the differing first step (one per lane) is not a
    // match; the row's milestone reads the same on both sides.
    expect(stepsMatchText(align)).toBe("10 of 12 steps match · 1 row differs");
  });

  it("keeps a fully identical pair matched at every step", () => {
    const align = alignLanes(laneOf(sdkLane(0, { score: 0.9 })), [
      laneOf(sdkLane(1, { first: FIRST[0], score: 0.9 })),
    ]);
    expect(align.rows.map((r) => r.change)).toEqual([
      "same",
      "same",
      "same",
      "same",
      "same",
    ]);
    expect(stepsMatchText(align)).toBe("12 of 12 steps match");
  });
});

describe("Side by side with two scored SDK runs", () => {
  it("marks the differing first step, and the count and toolbar agree", async () => {
    await mountWorkspace([
      sdkLane(0, { score: 0.9 }),
      sdkLane(1, { score: 0.25 }),
    ]);
    const rows = stepRows();
    const first = rows.find((r) => r.text.includes(FIRST[1]));
    expect(first).toBeTruthy();
    expect(first.text).toContain(FIRST[0]);
    expect(first.marks).toHaveLength(1);
    expect.soft(first.marks[0].glyph).not.toBe("=");
    expect.soft(first.marks[0].label).not.toBe(SAME);
    rows
      .filter((r) => r !== first)
      .forEach((r) => expect.soft(r.marks[0]?.glyph).toBe("="));
    // 8b16cf383d: the per-step `~` sits on the differing first step of each
    // lane and nowhere else, and the count leaves out exactly those two.
    expect.soft(first.stepMarks).toHaveLength(2);
    expect.soft(first.stepMarks[0]).toContain(FIRST[0]);
    expect.soft(first.stepMarks[1]).toContain(FIRST[1]);
    rows
      .filter((r) => r !== first)
      .forEach((r) => expect.soft(r.stepMarks).toEqual([]));
    expect.soft(matchText()).toBe("10 of 12 steps match · 1 row differs");
    expect.soft(matchText()).not.toMatch(/^12 of 12/);
    expect.soft(toolbar()).not.toContain("No differences");
  });

  it("counts the differing step in the toolbar when the scores agree", async () => {
    await mountWorkspace([
      sdkLane(0, { score: 0.9 }),
      sdkLane(1, { score: 0.9 }),
    ]);
    expect.soft(toolbar()).toContain("1 difference");
    expect.soft(toolbar()).not.toContain("No differences");
    // 8b16cf383d: the differing first step of each lane, nothing else.
    expect.soft(matchText()).toBe("10 of 12 steps match · 1 row differs");
  });

  it("reads No differences and every step matched for an identical pair", async () => {
    await mountWorkspace([
      sdkLane(0, { score: 0.9 }),
      sdkLane(1, { first: FIRST[0], score: 0.9 }),
    ]);
    const rows = stepRows();
    expect(rows).toHaveLength(5);
    rows.forEach((r) => expect.soft(r.marks[0]?.glyph).toBe("="));
    rows.forEach((r) => expect.soft(r.stepMarks).toEqual([]));
    expect.soft(matchText()).toBe("12 of 12 steps match");
    expect.soft(toolbar()).toContain("No differences");
  });
});
