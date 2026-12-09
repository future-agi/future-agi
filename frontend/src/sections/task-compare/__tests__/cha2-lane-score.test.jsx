import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, expect, it, vi } from "vitest";
import LaneHeader from "../LaneHeader";
import SummaryCard from "../SummaryCard";
import TaskCompareWorkspace from "../TaskCompareWorkspace";
import { laneNames, resultSummary, summarySentence } from "../storyGrid";
import { laneVerdict, pipTooltip } from "../workspaceModel";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));

const DATASET = "c4a20000-0000-4000-8000-000000000001";
const ROW = {
  row_id: "c4a20000-0000-4000-8000-000000000002",
  label: "T1",
  n: 1,
  title: "Invoice follow-up",
  checks: [],
  cells: {},
};
const NOT_SCORED = "Ran · not scored";
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

// Two SDK runs on one task: the first step differs, the rest is shared.
const FIRST = ["Confirm invoice", "Escalate missing invoice"];
const SHARED = ["Read account", "Look up order", "Draft reply", "Send reply"];
const sdkTrial = (i, value) => ({
  trial: 1,
  // The SDK reports a score without a pass/fail threshold.
  outcome: "unknown",
  trace_id: `trace-${i}`,
  final_answer: "Done",
  ...(value != null && {
    scores: { helpfulness: { value, passed: null, status: "assessed" } },
  }),
  checks: [{ key: "helpfulness", passed: null, score: value ?? null }],
  steps: [FIRST[i], ...SHARED].map((name, j) => ({
    n: j + 1,
    id: `span-${i}-${j}`,
    trace_id: `trace-${i}`,
    type: "tool_call",
    name,
    output: "ok",
  })),
});
const sdkLane = (i, value) => ({
  run_id: `c4a20000-0000-4000-8000-00000000001${i}`,
  label: `#${i + 1}`,
  name: i ? "Escalation agent" : "Invoice agent",
  kind: "sdk",
  ran_row: true,
  selected_trial: 1,
  trials: [sdkTrial(i, value)],
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
});

async function mountWorkspace(lanes) {
  // A laptop-wide window: every lane header is in full.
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
  await screen.findByRole("region", { name: "Summary" });
  return [...document.querySelectorAll("[data-lane-header]")];
}

it("shows each SDK lane's own score in its header, as the summary reads it", async () => {
  const headers = await mountWorkspace([sdkLane(0, 0.9), sdkLane(1, 0.25)]);
  expect(headers).toHaveLength(2);
  const sentence = screen.getByTestId("tc-summary-sentence").textContent;
  expect(sentence).toContain("Invoice agent took 5 steps and scored 0.90");
  expect(sentence).toContain("Escalation agent took 5 and scored 0.25");
  ["0.90", "0.25"].forEach((score, i) => {
    expect
      .soft(within(headers[i]).getAllByText(`Score ${score}`))
      .toHaveLength(1);
    expect.soft(headers[i].textContent).not.toContain(NOT_SCORED);
    expect
      .soft(within(headers[i]).getByRole("radio"))
      .toHaveAccessibleName(`Shown: Trial 1 · scored ${score}`);
  });
});

it("still reads Ran · not scored for an SDK lane without any score", async () => {
  const headers = await mountWorkspace([sdkLane(0, 0.9), sdkLane(1, null)]);
  expect(headers[0].textContent).not.toContain(NOT_SCORED);
  expect(within(headers[0]).getByText("Score 0.90")).toBeVisible();
  expect(within(headers[1]).getByText(NOT_SCORED)).toBeVisible();
  expect(headers[1].textContent).not.toMatch(/Score \d/);
  expect(screen.getByTestId("tc-summary-sentence").textContent).toContain(
    "Escalation agent took 5 and ran but was not scored",
  );
});

const displayLane = (wire) => {
  const trial = wire.trials[0];
  return {
    ...wire,
    id: wire.run_id,
    trial,
    verdict: laneVerdict(wire, trial),
  };
};

it("gives the lane header and the summary one score for the same lane", () => {
  const lanes = [sdkLane(0, 0.9), sdkLane(1, 0.25)].map(displayLane);
  const names = laneNames(lanes);
  render(
    <ThemeProvider theme={theme}>
      <SummaryCard
        summary={resultSummary({ lanes, names })}
        sentence={summarySentence({ lanes, names })}
        lanes={lanes}
      />
      {lanes.map((lane) => (
        <LaneHeader
          key={lane.id}
          lane={lane}
          trial={lane.trial}
          displayName={names.get(lane.id)}
          actions={[]}
        />
      ))}
    </ThemeProvider>,
  );
  expect(
    within(screen.getByRole("region", { name: "Summary" })).getByText(
      "Invoice agent took 5 steps and scored 0.90; Escalation agent took 5 and scored 0.25.",
    ),
  ).toBeVisible();
  const headers = [...document.querySelectorAll("[data-lane-header]")];
  expect.soft(within(headers[0]).getByText("Score 0.90")).toBeVisible();
  expect.soft(within(headers[1]).getByText("Score 0.25")).toBeVisible();
  expect.soft(screen.queryByText(NOT_SCORED)).not.toBeInTheDocument();
  expect(lanes.map((l) => l.verdict.score)).toEqual([0.9, 0.25]);
});

it("keeps the not-scored words for a finished SDK trial that has no score", () => {
  const lane = displayLane(sdkLane(1, null));
  expect(lane.verdict).toMatchObject({ label: NOT_SCORED, key: "unscored" });
  expect(pipTooltip(lane.trial)).toBe("Trial 1 · ran · not scored");
  // A partly scored trial (OME-990): its only number is a pass/fail
  // check's, so the lane stays unscored in the header and the summary.
  const partial = sdkLane(0, null);
  partial.trials[0].scores = {
    has_answer: { value: 1, passed: true, status: "assessed" },
    relevance: { value: null, passed: null, status: "assessed" },
  };
  partial.trials[0].checks = [
    { key: "has_answer", passed: true, score: 1 },
    { key: "relevance", passed: null, score: null },
  ];
  const partialLane = displayLane(partial);
  expect(partialLane.verdict.label).toBe(NOT_SCORED);
  expect(
    resultSummary({ lanes: [partialLane], names: laneNames([partialLane]) })
      .text,
  ).toBe("Invoice agent ran but was not scored.");
  render(
    <ThemeProvider theme={theme}>
      <LaneHeader lane={partialLane} trial={partialLane.trial} actions={[]} />
    </ThemeProvider>,
  );
  expect(screen.getByText(NOT_SCORED)).toBeVisible();
  expect(screen.queryByText(/^Score /)).not.toBeInTheDocument();
  // A threshold-free score beside a pass/fail check is still the lane's.
  const mixed = sdkLane(1, 0.25);
  mixed.trials[0].checks.push({ key: "has_answer", passed: true, score: 1 });
  expect(displayLane(mixed).verdict.label).toBe("Score 0.25");
  expect(laneVerdict(sdkLane(0, 0.9))).toMatchObject({
    label: "Score 0.90",
    score: 0.9,
    pass: 0,
    scored: 0,
  });
});
