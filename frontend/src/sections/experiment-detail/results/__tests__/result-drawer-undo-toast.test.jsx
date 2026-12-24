/* eslint-disable react/prop-types */
// Opening the result drawer immediately updates desktop toast
// placement so an undo toast sits left of the drawer instead of covering it,
// and the drawer's sticky footer is marked so toasts over a full-width drawer
// lift clear of its actions.
import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "src/utils/test-utils";
import {
  measureToastPlacement,
  TOAST_RIGHT_VAR,
} from "src/components/snackbar/toastPlacement";

const rowRead = vi.hoisted(() => ({ row: null }));
vi.mock("src/api/develop/run-results", async (original) => ({
  ...(await original()),
  useResultRow: (_d, _v, id, opts) =>
    opts?.enabled && id && rowRead.row?.example_id === id
      ? { data: rowRead.row, isFetching: false }
      : { data: undefined, isFetching: false },
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: undefined }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined }),
}));
vi.mock("src/sections/experiment-detail/matrix/useMatrixData", () => ({
  useRootCauses: () => ({ data: undefined, error: null }),
}));
vi.mock("src/sections/experiment-detail/matrix/MatrixHoverCard", () => ({
  returnedValue: () => null,
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (original) => ({
  ...(await original()),
  useDatasetKind: () => ({ kind: "dataset", dataset: null, isLoading: false }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, vi.fn()],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Find/FindBar", () => ({ default: () => null }));
vi.mock("src/sections/experiment-detail/iterate/IterateFromHereButton", () => ({
  default: () => (
    <button type="button" data-testid="drawer-footer-action">
      Test a fix from here
    </button>
  ),
}));
vi.mock(
  "src/sections/experiment-detail/results/drawer/ResultDrawerTabs",
  () => {
    const tabs = [
      {
        value: "compare",
        label: "Compare",
        Component: () => <div data-testid="compare-body">Compare body</div>,
      },
    ];
    return {
      RESULT_DRAWER_TABS: tabs,
      resultDrawerTab: () => tabs[0],
      visibleResultDrawerTabs: () => tabs,
    };
  },
);

import ResultDrawer from "../ResultDrawer";

const DATASET = "8b1c0f6e-0000-4000-8000-00000000d5e8";
const RUN = { run_id: "r1", label: "#1A", name: "Prompt run" };
const FIRST_ROW = {
  example_id: "e1",
  row_order: 0,
  inputs: { input: "Japan" },
  expected: { value: null },
  results: { r1: { status: "completed", output: "Kyoto" } },
  neighbors: { prev: null, next: null, position: 1, total: 1 },
};

const rect = (left, top, right, bottom) => ({
  left,
  top,
  right,
  bottom,
  x: left,
  y: top,
  width: right - left,
  height: bottom - top,
});

function Host({ initialRow = null }) {
  const [state, setState] = useState({ row: initialRow });
  const url = {
    ...state,
    patch: (patch) => setState((current) => ({ ...current, ...patch })),
  };
  return (
    <main id="main-content">
      <button
        type="button"
        data-testid="open-row"
        onClick={() => url.patch({ row: "e1" })}
      >
        Open row
      </button>
      <ResultDrawer
        datasetId={DATASET}
        view={{}}
        runs={[RUN]}
        runsById={{ r1: RUN }}
        colors={{}}
        baselineId="r1"
        summary={{ metrics: [] }}
        url={url}
        rowIds={["e1"]}
        grid={<div data-testid="grid" />}
      />
    </main>
  );
}

let clientWidthSpy;
beforeEach(() => {
  rowRead.row = FIRST_ROW;
  vi.stubGlobal("innerWidth", 1440);
  vi.stubGlobal("innerHeight", 720);
  clientWidthSpy = vi.spyOn(document.documentElement, "clientWidth", "get").mockReturnValue(
    1440,
  );
});

afterEach(() => {
  cleanup();
  rowRead.row = null;
  document.body.removeAttribute("style");
  vi.unstubAllGlobals();
  clientWidthSpy?.mockRestore();
  vi.unstubAllGlobals();
});

describe("result drawer row menu", () => {
  // The results read sends both ids (results_grid.build_rows).
  it.each([
    ["the dataset's own row", "d1", "d1"],
    ["the example when it never was a dataset row", null, "e1"],
  ])("'Open in dataset' opens %s", (_name, legacyRowId, opened) => {
    rowRead.row = { ...FIRST_ROW, legacy_row_id: legacyRowId };
    render(<Host initialRow="e1" />);
    act(() => screen.getByRole("button", { name: "More row actions" }).click());
    act(() => screen.getByText("Open in dataset").click());
    expect(new URLSearchParams(window.location.search).get("row")).toBe(opened);
    window.history.replaceState(null, "", "/");
  });
});

describe("result drawer toast clearance on desktop", () => {
  it("moves toast placement left of the result drawer immediately when it opens", () => {
    const nativeRect = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function () {
        if (this.id === "main-content") return rect(240, 0, 1440, 720);
        if (this.getAttribute("data-testid") === "result-drawer-overlay")
          return rect(880, 96, 1440, 720);
        return nativeRect.call(this);
      },
    );

    render(<Host initialRow={null} />);
    document.body.style.setProperty(TOAST_RIGHT_VAR, "16px");

    act(() => {
      screen.getByTestId("open-row").click();
    });

    expect(screen.getByTestId("result-drawer-overlay")).toBeInTheDocument();
    // 16 px left of x = 880 in a 1440 px viewport => right inset = 1440 - 864 = 576 px.
    expect(document.body.style.getPropertyValue(TOAST_RIGHT_VAR)).toBe("576px");
  });

  it("marks the sticky footer so a bottom-right toast over a wide drawer lifts above its action", () => {
    const nativeRect = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function () {
        if (this.id === "main-content") return rect(240, 0, 1440, 720);
        if (this.hasAttribute("data-toast-clear"))
          return rect(880, 660, 1440, 720);
        return nativeRect.call(this);
      },
    );

    render(<Host initialRow="e1" />);
    const action = screen.getByTestId("drawer-footer-action");
    const clearBand = action.closest("[data-toast-clear]");
    expect(clearBand).not.toBeNull();

    const place = measureToastPlacement(document, window);
    // 720 - 660 + 8 = 68 px above the bottom edge.
    expect(place.lift).toBeGreaterThanOrEqual(68);
  });
});
