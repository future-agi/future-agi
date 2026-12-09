import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { MemoryRouter } from "react-router-dom";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { afterEach, expect, it, vi } from "vitest";
import TaskCompareWorkspace from "../TaskCompareWorkspace";
import { outcomePhrase, resultSummary } from "../storyGrid";
import { laneVerdict } from "../workspaceModel";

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
const theme = createTheme({ palette: palette("light") });
const reply = (result) => ({ data: { status: true, result } });

const trialOf = (i, outcomes, value) =>
  outcomes.map((outcome, k) => {
    const passed = outcome === "unknown" ? null : outcome === "pass";
    return {
      trial: k + 1,
      outcome,
      trace_id: `trace-${i}-${k}`,
      final_answer: "Done",
      ...(value != null && {
        scores: {
          helpfulness: { value, passed, status: "assessed" },
        },
      }),
      checks: [{ key: "helpfulness", passed, score: value ?? null }],
      steps: ["Read account", "Send reply"].map((name, j) => ({
        n: j + 1,
        id: `span-${i}-${k}-${j}`,
        trace_id: `trace-${i}-${k}`,
        type: "tool_call",
        name,
        output: "ok",
      })),
    };
  });
const lane = (i, outcomes, value, name) => ({
  run_id: `c4a30000-0000-4000-8000-00000000001${i}`,
  label: `#${i + 1}`,
  name,
  kind: "sdk",
  ran_row: true,
  selected_trial: 1,
  trials: trialOf(i, outcomes, value),
});
const displayLane = (wire) => {
  const trial = wire.trials[0];
  return { ...wire, id: wire.run_id, trial, verdict: laneVerdict(wire, trial) };
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  get.mockReset();
});

async function mountAt(width, lanes) {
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
}

it("reads the pass/fail outcome beside the score for a lane with a pass/fail rule", () => {
  const passed = displayLane(lane(0, ["pass"], 0.9, "Invoice agent"));
  const failedAll = displayLane(
    lane(1, ["fail", "fail", "fail"], 0.25, "Escalation agent"),
  );
  const partly = displayLane(
    lane(2, ["pass", "pass", "fail"], 0.67, "Refund agent"),
  );
  expect(outcomePhrase(passed.verdict, passed)).toBe("passed, scored 0.90");
  expect(outcomePhrase(failedAll.verdict, failedAll)).toBe(
    "failed all 3 tries, scored 0.25",
  );
  expect(outcomePhrase(partly.verdict, partly)).toBe(
    "passed 2 of 3 tries, scored 0.67",
  );
  const names = new Map([
    [passed.id, "Invoice agent"],
    [failedAll.id, "Escalation agent"],
  ]);
  expect(resultSummary({ lanes: [passed, failedAll], names }).text).toBe(
    "Invoice agent passed, scored 0.90; Escalation agent failed all 3 tries, scored 0.25.",
  );
});

it("keeps a score-only lane at scored and an unscored lane at not scored", () => {
  const scoreOnly = displayLane(lane(0, ["unknown"], 0.9, "Invoice agent"));
  const unscored = displayLane(lane(1, ["unknown"], null, "Escalation agent"));
  expect(scoreOnly.verdict.key).toBe("score");
  expect(outcomePhrase(scoreOnly.verdict, scoreOnly)).toBe("scored 0.90");
  expect(outcomePhrase(unscored.verdict, unscored)).toBe(
    "ran but was not scored",
  );
});

it("shows passed and failed beside each score in the 390 px summary", async () => {
  await mountAt(390, [
    lane(0, ["pass"], 0.9, "Invoice agent"),
    lane(1, ["fail"], 0.25, "Escalation agent"),
  ]);
  const sentence = screen.getByTestId("tc-summary-sentence");
  expect(sentence).toBeVisible();
  expect(sentence.textContent).toContain(
    "Invoice agent took 2 steps and passed, scored 0.90",
  );
  expect(sentence.textContent).toContain(
    "Escalation agent took 2 and failed, scored 0.25",
  );
  expect(within(sentence).getByText(/passed/)).toBeVisible();
});
