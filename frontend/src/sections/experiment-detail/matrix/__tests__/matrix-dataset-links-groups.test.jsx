/* eslint-disable react/prop-types */
// The Matrix over the shape `results_matrix.matrix_results` sends: `row_id` is
// the example's id and `legacy_row_id` the dataset's own row (null for an
// uploaded example), `failed_evals` holds each run's own metric ids, `source`
// is always null, and a metadata key exists only when an example has it.
import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ matrixData: null, noop: () => {} }));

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
  useAuthContext: () => ({ role: "Owner" }),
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
  default: () => ({ cellItems: () => [], withLines: (roles) => roles }),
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
    default: forwardRef(function MatrixGridStub({ model, onHoverCell }, _ref) {
      return (
        <div>
          <div data-testid="groups">
            {(model.groups ?? [])
              .map((g) => `${g.key}:${g.rows.length}`)
              .join("|")}
          </div>
          <button
            onClick={(e) =>
              onHoverCell(e.currentTarget, model.rows[0], model.runIds[1])
            }
          >
            hover a cell
          </button>
        </div>
      );
    }),
  };
});
vi.mock("../MatrixHeader", async (importOriginal) => ({
  ...(await importOriginal()),
  MatrixToolbar: ({ groupOptions, viewActions, extra }) => (
    <div>
      <div data-testid="group-options">
        {groupOptions.map((o) => o.value).join(",")}
      </div>
      {viewActions.map((a) => (
        <button key={a.id} onClick={a.onClick}>
          {a.label}
        </button>
      ))}
      {extra}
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
// The two experiments' own ids of one evaluator, and one nothing names.
const LOCAL_B = "a7ed6955-9691-4432-9a5a-98b8884c72ad";
const LOCAL_C = "b1ed6955-9691-4432-9a5a-98b8884c72ad";
const UNNAMED = "c2ed6955-9691-4432-9a5a-98b8884c72ad";
const cell = (passed, failedEvals = []) => ({
  trials: [true, passed],
  trial_numbers: [1, 2],
  result_ids: ["result-1", "result-2"],
  cost_usd: [null, null],
  wall_ms: [12, 12],
  trace_ids: [null, null],
  trace_summary: [1, 2].map((n) => ({
    status: "completed",
    trial_number: n,
    carried: false,
  })),
  failed_evals: [[], failedEvals],
  passed_evals: [[], []],
  carried: [false, false],
  scores: {},
});
const row = (n, cells, extra = {}) => ({
  row_id: `e${n}000000-0000-5000-8000-000000000000`,
  legacy_row_id: `d${n}000000-0000-4000-8000-000000000000`,
  label: String(n),
  expected: null,
  metadata: {},
  group_values: {},
  values: { question: `case ${n}` },
  source: null,
  cells,
  ...extra,
});
const ROWS = [
  row(1, { [B]: cell(false, [LOCAL_B]), [C]: cell(false, [LOCAL_C]) }),
  row(2, { [B]: cell(true), [C]: cell(true) }),
  row(3, { [B]: cell(true), [C]: cell(false, [LOCAL_C]) }),
  row(4, { [B]: cell(false, [UNNAMED]), [C]: cell(true) }),
];
const column = {
  trials: 2,
  status: "completed",
  trial_count_source: "immutable_plan",
  pass_fail_evals: 1,
};
const matrixOf = (rows, summary = {}) => ({
  total: rows.length,
  rows,
  columns: { [B]: column, [C]: column },
  summary: {
    runs: [
      { run_id: B, label: "#1", status: "completed" },
      { run_id: C, label: "#2", status: "completed" },
    ],
    metrics: [
      {
        key: "9d1c9d0f-5a7e-5a0b-8f7e-0b8f2f8d7c11",
        name: "order_found",
        local_metric_ids: { [B]: LOCAL_B, [C]: LOCAL_C },
      },
    ],
    metadata_keys: [],
    metadata_values: {},
    ...summary,
  },
});

const Url = () => {
  const { pathname, search } = useLocation();
  return <div data-testid="url">{`${pathname}${search}`}</div>;
};
const url = () =>
  new URL(screen.getByTestId("url").textContent, "http://localhost");

function show(matrix, group) {
  h.matrixData = {
    matrix,
    isLoading: false,
    isError: false,
    error: null,
    refetch: h.noop,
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
  return render(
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
        <Url />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  h.records = [
    { run_id: B, label: "#1", comparison_group: "plan" },
    { run_id: C, label: "#2", comparison_group: "plan" },
  ];
});
afterEach(() => {
  vi.useRealTimers();
  cleanup();
});

describe("Row checks open the dataset's own rows", () => {
  it("'Review these rows' names the rows by their dataset row id", () => {
    show(matrixOf(ROWS));
    fireEvent.click(screen.getByText("Row checks…"));
    fireEvent.click(screen.getByText("Review these rows →"));
    const { pathname, searchParams } = url();
    expect(pathname).toBe("/dashboard/develop/ds-1");
    expect(searchParams.get("row")).toBe(ROWS[0].legacy_row_id);
    const [filter] = JSON.parse(searchParams.get("filters"));
    expect(filter.column_id).toBe("system:row_ids");
    expect(filter.filter_config.filter_value).toEqual([ROWS[0].legacy_row_id]);
  });

  it("'Consider harder variants' does too", () => {
    show(matrixOf(ROWS));
    fireEvent.click(screen.getByText("Row checks…"));
    fireEvent.click(screen.getByText("Consider harder variants →"));
    const [filter] = JSON.parse(url().searchParams.get("filters"));
    expect(filter.filter_config.filter_value).toEqual([ROWS[1].legacy_row_id]);
  });

  it("offers neither for uploaded examples, which have no dataset row", () => {
    show(matrixOf(ROWS.map((r) => ({ ...r, legacy_row_id: null }))));
    fireEvent.click(screen.getByText("Row checks…"));
    expect(screen.getByText(/no run passes every time/)).toBeInTheDocument();
    expect(screen.queryByText("Review these rows →")).toBeNull();
    expect(screen.queryByText("Consider harder variants →")).toBeNull();
  });
});

describe("The cell card", () => {
  const hover = () => {
    vi.useFakeTimers();
    fireEvent.click(screen.getByText("hover a cell"));
    act(() => vi.advanceTimersByTime(400));
    vi.useRealTimers();
  };

  it("'Add a note' opens the dataset row with the failed trial's number", () => {
    show(matrixOf([ROWS[0]]));
    hover();
    fireEvent.click(screen.getByRole("button", { name: "Add a note" }));
    const { searchParams } = url();
    expect(searchParams.get("row")).toBe(ROWS[0].legacy_row_id);
    expect(searchParams.get("noteDraft")).toBe("#2 · trial 2: ");
  });

  it("offers no note on an uploaded example", () => {
    show(matrixOf([{ ...ROWS[0], legacy_row_id: null }]));
    hover();
    expect(screen.getByRole("button", { name: "Add a note" })).toBeDisabled();
  });

  it("does not claim that later evaluators did not run", () => {
    show(matrixOf([ROWS[0]]));
    hover();
    expect(screen.getByText("Order found ✕")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(/not reached/);
  });
});

describe("Group", () => {
  it("names a failed eval once, whichever run's id it came with", () => {
    show(matrixOf(ROWS), "failed_eval");
    expect(screen.getByTestId("groups").textContent.split("|").sort()).toEqual([
      "A check:1",
      "No failed eval:1",
      "Order found:2",
    ]);
  });

  it("offers Category, Difficulty, Split and Source only when rows have them", () => {
    show(matrixOf(ROWS));
    expect(screen.getByTestId("group-options")).toHaveTextContent(
      /^failed_eval,none$/,
    );
    cleanup();
    const split = ROWS.map((r) => ({ ...r, group_values: { split: "test" } }));
    show(matrixOf(split, { metadata_keys: ["split"] }));
    expect(screen.getByTestId("group-options")).toHaveTextContent(
      /^split,failed_eval,none$/,
    );
  });
});
