import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import ExperimentMatrix from "src/pages/dashboard/Develop/ExperimentMatrix";
import CompareWrapperView from "../../CompareWrapperView";
import { matrixBaselineIds } from "../comparableRuns";

const h = vi.hoisted(() => ({ runs: [], reads: [], noop: () => {} }));

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({
    data: { dataset_id: "dataset", runs: h.runs },
  }),
  useDatasetRuns: () => ({
    data: { results: h.runs, pinned_run_id: h.runs[0]?.run_id },
  }),
}));
vi.mock("../useMatrixData", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (args) => {
    h.reads.push(args);
    return { runsById: {}, allRuns: [], inView: [], matrix: null };
  },
}));
vi.mock("../useVoiceMatrix", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunConfigs: () => ({}),
}));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useCandidateRunId: () => null,
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({}),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const A = "11111111-1111-4111-8111-111111111111";
const B = "22222222-2222-4222-8222-222222222222";
const C = "33333333-3333-4333-8333-333333333333";
// #3 was recorded before #2: compare uses age rather than run ID.
const createdAt = {
  [A]: "2026-01-01T00:00:00Z",
  [C]: "2026-01-02T00:00:00Z",
  [B]: "2026-01-03T00:00:00Z",
};
const run = (id, label, group) => ({
  run_id: id,
  label,
  experiment_id: "experiment",
  comparison_group: group,
  created_at: createdAt[id],
});
const noPlan = run(A, "#1", null);
const completePlan = [run(C, "#3", "shared-plan"), run(B, "#2", "shared-plan")];

function openMatrix(runs, search = "", compare = false) {
  h.runs = runs;
  const path = compare
    ? "/dashboard/develop/:dataset/compare/matrix"
    : "/dashboard/develop/experiment/:experimentId/matrix";
  const entry = path
    .replace(":experimentId", "experiment")
    .replace(":dataset", "dataset");
  render(
    <QueryClientProvider client={new QueryClient()}>
      <HelmetProvider>
        <MemoryRouter initialEntries={[`${entry}${search}`]}>
          <Routes>
            <Route
              path={path}
              element={
                compare ? (
                  <CompareWrapperView tab="matrix" />
                ) : (
                  <ExperimentMatrix />
                )
              }
            />
          </Routes>
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  h.reads = [];
});

describe("baseline on the experiment Matrix", () => {
  it("starts with the first run it can line up, not a pinned run without a trial plan", () => {
    openMatrix([noPlan, ...completePlan]);
    expect(h.reads.at(-1)).toMatchObject({ runIds: [C, B], baselineId: C });
    expect(h.reads.every(({ runIds }) => !runIds.includes(A))).toBe(true);
    expect(
      screen.getByRole("combobox", { name: "Run history" }),
    ).toHaveDisplayValue("Runs #3, #2");
  });

  it("starts with a run that has a peer when the newest run is in its own group", () => {
    openMatrix([run(A, "#1", "older-plan"), ...completePlan]);
    expect(h.reads.at(-1)).toMatchObject({ runIds: [C, B], baselineId: C });
  });

  it("ignores a requested baseline without a trial plan", () => {
    openMatrix([noPlan, ...completePlan], `?baseline=${A}`);
    expect(h.reads.at(-1)).toMatchObject({ runIds: [C, B], baselineId: C });
  });

  it("keeps a requested baseline when it can be lined up", () => {
    openMatrix([noPlan, ...completePlan], `?baseline=${B}`);
    expect(h.reads.at(-1)).toMatchObject({ runIds: [C, B], baselineId: B });
  });

  it("offers to pick runs and explains why when no trial plan is available", () => {
    openMatrix([noPlan, run(B, "#2", null)]);
    expect(h.reads.at(-1)).toMatchObject({ runIds: [], baselineId: null });
    expect(
      screen.getByText(
        /Pick at least 2 runs to compare.*trial plans are unavailable/i,
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Add runs" })).toBeVisible();
  });
});

describe("baseline on the dataset compare Matrix", () => {
  it.each(["", `&baseline=${A}`])(
    "uses the first run with a peer instead of an isolated baseline (url suffix %s)",
    (suffix) => {
      openMatrix(
        [run(A, "#1", "older-plan"), ...completePlan],
        `?runs=${[A, C, B].join(",")}${suffix}`,
        true,
      );
      expect(h.reads.at(-1)).toMatchObject({ runIds: [C, B], baselineId: C });
      expect(screen.getByTestId("compare-lineup-notice")).toHaveTextContent(
        "Summary, Matrix and Data compare baseline #3 and candidate #2, the runs that line up with the baseline row by row. Run #1 is left out: it uses a different dataset version, trials or evaluators.",
      );
    },
  );

  it("offers only baselines that can be lined up in the Matrix picker", () => {
    const runs = [run(A, "#1", "older-plan"), ...completePlan];
    expect(matrixBaselineIds([A, C, B], runs)).toEqual([C, B]);
    expect(matrixBaselineIds([A, C], runs)).toEqual([A, C]);
    expect(matrixBaselineIds([A, "unknown"], runs)).toBeNull();
  });

  it("keeps a requested baseline if it has a peer", () => {
    openMatrix(
      [run(A, "#1", "older-plan"), ...completePlan],
      `?runs=${[A, C, B].join(",")}&baseline=${B}`,
      true,
    );
    expect(h.reads.at(-1)).toMatchObject({ runIds: [B, C], baselineId: B });
  });
});
