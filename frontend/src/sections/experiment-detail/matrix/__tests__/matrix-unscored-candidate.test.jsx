/* eslint-disable react/prop-types */
// The Matrix sentence of a page candidate whose rows wait for a score. It read
// "Don't ship Loud bot (#3) yet: it fails Row 1, Row 2 and 1 more, which Plain
// bot (#12) passes.": another run's rows under #3's name, while the same page
// showed a dash for #3's success rate and 0 worse.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  matrixData: null,
  records: [],
  noop: () => {},
}));

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetRuns: () => ({
    data: { results: h.records, pinned_run_id: null },
    isLoading: false,
  }),
}));
vi.mock("../useMatrixData", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => h.matrixData,
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunConfigs: () => ({ data: undefined, held: false }),
}));
vi.mock("../useVoiceMatrix", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("src/sections/common/ux/oneview/useViewportDensity", () => ({
  default: () => "regular",
}));
vi.mock("src/sections/common/Runs/runColors", () => ({
  useRunColors: () => ({}),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows", dataset: null }),
}));
vi.mock("src/sections/common/MatrixRuns/MatrixRunMenu", () => ({
  default: () => ({
    columnItems: () => [],
    cellItems: () => [],
    withLines: (roles) => roles,
  }),
}));
vi.mock("src/sections/common/ux/useShortcuts", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.noop,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../results/ResultDrawer", () => ({
  default: ({ grid }) => <div>{grid}</div>,
}));
vi.mock("../MatrixGrid", async (importOriginal) => {
  const { forwardRef } = await import("react");
  return {
    ...(await importOriginal()),
    default: forwardRef(function MatrixGridStub(_props, _ref) {
      return <div data-testid="matrix-grid" />;
    }),
  };
});
vi.mock("../MatrixHeader", async (importOriginal) => ({
  ...(await importOriginal()),
  MatrixToolbar: () => null,
}));
vi.mock("../MatrixLegend", async (importOriginal) => ({
  ...(await importOriginal()),
  LegendHelp: () => null,
}));
vi.mock("../ParetoStrip", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../PatternCallout", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("../MatrixHoverCard", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("src/sections/common/ux/toast", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.noop,
}));

import MatrixView from "../MatrixView";
import {
  LOUD_OLD,
  PLAIN,
  POLITE,
  RUNS,
  RUN_IDS,
  matrixOf,
} from "./unscoredRuns.fixture";

const renderMatrix = (cand) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={[
          `/dashboard/develop/experiment/exp-1/matrix?cand=${cand}`,
        ]}
      >
        <MatrixView
          mode="experiment"
          datasetId="ds-1"
          experimentId="exp-1"
          runIds={RUN_IDS}
          baselineId={PLAIN}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

beforeEach(() => {
  h.records = RUNS;
  h.matrixData = {
    matrix: matrixOf(),
    isLoading: false,
    isError: false,
    error: null,
    refetch: h.noop,
    running: false,
    allRuns: RUNS,
    runsById: Object.fromEntries(RUNS.map((r) => [r.run_id, r])),
    inView: RUNS,
    rootCauses: null,
    frontierShift: null,
  };
});
afterEach(() => cleanup());

describe("the Matrix sentence of the page candidate", () => {
  it("says the rows are not scored yet, never another run's failures", () => {
    renderMatrix(LOUD_OLD);
    expect(screen.getByTestId("verdict-sentence")).toHaveTextContent(
      // Short answer scored rows 1 and 4 in both runs, and passed them.
      /^No row got worse on the 2 with scores in both runs\. Not fully scored yet: 4 of 4 rows for Loud bot \(#3\)\.$/,
    );
    // `Why` would open the rows another run got worse on.
    expect(screen.queryByRole("button", { name: /^Why/ })).toBeNull();
  });

  it("still names the rows a scored candidate fails", () => {
    renderMatrix(POLITE);
    expect(screen.getByTestId("verdict-sentence")).toHaveTextContent(
      "Don't ship Polite bot (#11) yet: it fails Row 1, Row 2 and 1 more, which Plain bot (#12) passes.",
    );
    expect(
      screen.getAllByRole("button", { name: /^Why/ }).length,
    ).toBeGreaterThan(0);
  });
});
