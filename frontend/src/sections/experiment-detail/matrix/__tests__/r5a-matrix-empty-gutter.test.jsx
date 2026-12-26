/* eslint-disable react/prop-types */
// Compare runs on a 390 px phone: the Matrix empty state for runs that
// can't be lined up ("#1, #4 and #3 can't be lined up row by row: ...")
// ran edge to edge, its text flush on both screen edges. It now keeps the
// page's side gutter (at least 16 px each side) at every width, and the
// "Pick at least 2 runs" line keeps it too.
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
      return <div data-testid="matrix-grid">{model.runIds.join(",")}</div>;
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
vi.mock("../../results/VerdictFold", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("src/sections/common/ux/toast", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.noop,
}));

import MatrixView from "../MatrixView";

const A = "11111111-1111-4111-8111-111111111111";
const B = "33333333-3333-4333-8333-333333333333";
const C = "44444444-4444-4444-8444-444444444444";
// The walk's pick: #1 (baseline) uses other evaluators than #3 and #4.
const RECORDS = [
  { run_id: A, label: "#1", comparison_group: "plan-old" },
  { run_id: B, label: "#3", comparison_group: "plan-new" },
  { run_id: C, label: "#4", comparison_group: "plan-new" },
];
const idle = () => ({
  matrix: null,
  isLoading: false,
  isError: false,
  error: null,
  refetch: vi.fn(),
  running: false,
  allRuns: [],
  runsById: {},
  inView: [],
  rootCauses: null,
  frontierShift: null,
});

const viewport = (phone) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: phone ? /max-width/.test(query) : /min-width/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

const renderCompare = (runIds, baselineId = A) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={[
          `/dashboard/develop/ds-1/compare/matrix?runs=${runIds.join(",")}&baseline=${baselineId}`,
        ]}
      >
        <MatrixView
          mode="compare"
          datasetId="ds-1"
          runIds={runIds}
          baselineId={baselineId}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

const px = (value) => parseFloat(value || "0") || 0;
// The room between the text box and each edge of the page: the padding and
// margin of the text and of every box around it, up to the page's root.
const gutters = (el, root) => {
  let left = 0;
  let right = 0;
  for (let node = el; node && node !== root; node = node.parentElement) {
    const s = getComputedStyle(node);
    left += px(s.paddingLeft) + px(s.marginLeft);
    right += px(s.paddingRight) + px(s.marginRight);
  }
  return { left, right };
};

let saved;
beforeEach(() => {
  saved = window.matchMedia;
  h.records = RECORDS;
  h.r1Loading = false;
  h.matrixArgs = [];
  h.matrixData = idle();
});
afterEach(() => {
  cleanup();
  window.matchMedia = saved;
});

describe("Matrix empty state keeps the page's side gutter", () => {
  it.each([
    ["a 390 px phone", true],
    ["a 1440 px window", false],
  ])(
    "on %s the can't-be-lined-up line sits at least 16 px from both edges",
    (_name, phone) => {
      viewport(phone);
      const { container } = renderCompare([A, C, B]);
      const line = screen.getByTestId("matrix-left-out");
      expect(line).toHaveTextContent(
        "#1, #4 and #3 can't be lined up row by row: they use different dataset versions, trial plans or evaluators. Pick runs that share all three.",
      );
      const { left, right } = gutters(line, container);
      expect(left).toBeGreaterThanOrEqual(16);
      expect(right).toBeGreaterThanOrEqual(16);
    },
  );

  it("keeps the gutter for 'Pick at least 2 runs' on a phone", () => {
    viewport(true);
    const { container } = renderCompare([A]);
    const line = screen.getByText(/Matrix works with any runs on this dataset/);
    const { left, right } = gutters(line, container);
    expect(left).toBeGreaterThanOrEqual(16);
    expect(right).toBeGreaterThanOrEqual(16);
  });
});
