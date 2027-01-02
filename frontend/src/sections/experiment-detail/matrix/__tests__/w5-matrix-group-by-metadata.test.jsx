/* eslint-disable react/prop-types */
// The Matrix's "Group by" offers the example metadata the results read now
// sends (R3 `rows[].group_values`, as `results_matrix` builds it from the
// example's public scalar metadata), and a chosen key splits the rows.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  records: [],
  r1Loading: false,
  matrixArgs: [],
  matrixData: null,
  noop: () => {},
}));

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetRuns: () => ({
    data: { results: h.records, pinned_run_id: null },
    isLoading: h.r1Loading,
  }),
}));
vi.mock("../useMatrixData", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (args) => {
    h.matrixArgs.push(args);
    return h.matrixData;
  },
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
  default: ({ excludeIds, label }) => (
    <button data-testid="run-picker" data-exclude={excludeIds.join(",")}>
      {label}
    </button>
  ),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// The loaded matrix: the drawer shows the grid it is given; the grid, the
// toolbar, the verdict line, the chart and the cards are stand-ins.
vi.mock("../../results/ResultDrawer", () => ({
  default: ({ grid }) => <div data-testid="matrix-drawer">{grid}</div>,
}));
vi.mock("../MatrixGrid", async (importOriginal) => {
  const { forwardRef } = await import("react");
  return {
    ...(await importOriginal()),
    default: forwardRef(function MatrixGridStub({ model }, _ref) {
      return (
        <div data-testid="matrix-grid">
          {(model.groups ?? [])
            .map((g) => `${g.key}:${g.rows.length}`)
            .join("|")}
        </div>
      );
    }),
  };
});
vi.mock("../MatrixHeader", async (importOriginal) => ({
  ...(await importOriginal()),
  MatrixToolbar: ({ groupOptions }) => (
    <div data-testid="group-options">
      {groupOptions.map((o) => o.value).join(",")}
    </div>
  ),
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
vi.mock("../../results/VerdictFold", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("src/sections/common/ux/toast", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.noop,
}));

import MatrixView from "../MatrixView";

const B = "22222222-2222-4222-8222-222222222222";
const C = "33333333-3333-4333-8333-333333333333";
const doneCell = (pass) => ({
  trials: [pass],
  trial_numbers: [1],
  result_ids: [`result-${pass}`],
  cost_usd: [null],
  wall_ms: [12],
  trace_ids: [null],
  trace_summary: [{ status: "completed", trial_number: 1, carried: false }],
  failed_evals: [[]],
  carried: [false],
  scores: {},
});
// Rows as the backend sends them: `metadata` as stored, `group_values` the
// public scalar part of it (split bookkeeping dropped, nested values out).
const TIERS = ["gold", "free", "gold", "free"];
const MATRIX = {
  total: 4,
  rows: TIERS.map((tier, i) => ({
    row_id: `row-${i}`,
    label: `T${i + 1}`,
    metadata: { tier, split_name: "x" },
    group_values: { tier },
    values: {},
    source: null,
    cells: { [B]: doneCell(1), [C]: doneCell(i % 2 === 0 ? 1 : 0) },
  })),
  columns: {
    [B]: {
      trials: 1,
      status: "completed",
      trial_count_source: "immutable_plan",
    },
    [C]: {
      trials: 1,
      status: "completed",
      trial_count_source: "immutable_plan",
    },
  },
  summary: {
    runs: [
      { run_id: B, label: "#1", status: "completed" },
      { run_id: C, label: "#2", status: "completed" },
    ],
    metrics: [],
    metadata_keys: ["tier"],
    metadata_values: { tier: ["free", "gold"] },
  },
};

const renderMatrix = (group) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={[
          `/dashboard/develop/ds-1/compare/matrix?runs=${B},${C}&baseline=${B}${group ? `&group=${group}` : ""}`,
        ]}
      >
        <MatrixView
          mode="compare"
          datasetId="ds-1"
          runIds={[B, C]}
          baselineId={B}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

beforeEach(() => {
  h.records = [
    { run_id: B, label: "#1", comparison_group: "plan" },
    { run_id: C, label: "#2", comparison_group: "plan" },
  ];
  h.r1Loading = false;
  h.matrixArgs = [];
  h.matrixData = {
    matrix: MATRIX,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
    running: false,
    allRuns: [],
    runsById: {
      [B]: { run_id: B, label: "#1", status: "completed" },
      [C]: { run_id: C, label: "#2", status: "completed" },
    },
    inView: [],
    rootCauses: null,
    frontierShift: null,
  };
});
afterEach(() => cleanup());

// A key only some rows carry: the first row has none, the later rows do.
const sparse = (withSummary) => ({
  ...MATRIX,
  rows: [0, 1, 2, 3, 4, 5].map((i) => ({
    ...MATRIX.rows[i % 4],
    row_id: `row-${i}`,
    group_values: i === 0 ? {} : { tier: i % 2 ? "gold" : "free" },
  })),
  summary: withSummary
    ? MATRIX.summary
    : { ...MATRIX.summary, metadata_keys: undefined },
});

describe("Matrix Group by a key the first row lacks", () => {
  it.each([true, false])(
    "still offers it (summary keys: %s)",
    (withSummary) => {
      h.matrixData = { ...h.matrixData, matrix: sparse(withSummary) };
      renderMatrix();
      const options = screen
        .getByTestId("group-options")
        .textContent.split(",");
      expect(options).toContain("meta:tier");
    },
  );
});

describe("Matrix Group by example metadata", () => {
  it("offers the metadata key the rows carry, and not the split bookkeeping", () => {
    renderMatrix();
    const options = screen.getByTestId("group-options").textContent.split(",");
    expect(options).toContain("meta:tier");
    expect(options.filter((o) => o.startsWith("meta:"))).toEqual(["meta:tier"]);
  });

  it("splits the rows into one group per value of the chosen key", () => {
    renderMatrix("meta:tier");
    expect(screen.getByTestId("matrix-grid")).toHaveTextContent(
      /^gold:2\|free:2$|^free:2\|gold:2$/,
    );
  });
});
