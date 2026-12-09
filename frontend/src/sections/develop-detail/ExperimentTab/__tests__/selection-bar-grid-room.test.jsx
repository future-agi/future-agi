// OME-940: around 640 px wide the compare SelectionBar wraps taller and
// publishes a larger --fa-selection-gutter that LeaderboardGrid subtracts via
// padding-bottom. Below 1440 px, the grid container's minimum height must
// account for that gutter so enough room remains for the experiments grid,
// while layout above 1439 px stays unchanged.
import React, { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";
import axios from "src/utils/axios";
import { LeaderboardShell } from "../LeaderboardStates";
import { LeaderboardGridWithLoadingLine } from "../numbersLoading";
import SelectionBar, { SELECTION_GUTTER_VAR } from "../SelectionBar";

const RUNS = [1, 2, 3].map((n) => ({
  run_id: `run-${n}`,
  label: `#${n}`,
  experiment_id: `experiment-${n}`,
  experiment_name: `Experiment ${n}`,
  status: "Completed",
  listed: true,
  dataset_version: { id: "snapshot", number: 1 },
  trials: 1,
  progress: { done: 10, total: 10 },
  success_rate: { passed: 6 + n, total: 10 },
}));

const noop = () => {};

const mediaApplies = (media, width) => {
  if (media === "base") return true;
  const min = /min-width:([\d.]+)px/.exec(media);
  const max = /max-width:([\d.]+)px/.exec(media);
  return (
    (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]))
  );
};

const resolveVars = (value) =>
  String(value).replace(/var\((--[\w-]+),\s*([^)]+)\)/g, (_, name, fallback) =>
    (document.body.style.getPropertyValue(name) || fallback.trim()).trim(),
  );

function propAt(el, prop, width) {
  const rules = rulesOf(el);
  let value = rules.base?.[prop];
  for (const [media, decls] of Object.entries(rules)) {
    if (media !== "base" && mediaApplies(media, width) && decls[prop]) {
      value = decls[prop];
    }
  }
  return value;
}

const reservePx = () =>
  parseFloat(document.body.style.getPropertyValue(SELECTION_GUTTER_VAR)) || 0;

const rect = (left, top, right, bottom) => ({
  left,
  top,
  right,
  bottom,
  width: right - left,
  height: bottom - top,
});

function Board() {
  const [selected, setSelected] = useState(RUNS);
  const view = {
    datasetId: "dataset",
    runs: RUNS,
    allRuns: RUNS,
    version: "all",
    q: "",
    activeFilters: [],
    isFiltered: false,
    baselineRun: null,
    setQ: noop,
    setFilters: noop,
    setVersion: noop,
    query: {
      data: { results: RUNS },
      isLoading: false,
      isError: false,
      dataUpdatedAt: 0,
      refetch: noop,
    },
  };
  return (
    <main id="main-content">
      {selected.length > 0 && (
        <SelectionBar
          selected={selected}
          allRuns={RUNS}
          datasetId="dataset"
          navigate={noop}
          onPin={noop}
          onRerun={noop}
          onDelete={noop}
          onCancel={() => setSelected([])}
        />
      )}
      <LeaderboardShell
        view={view}
        onClearFilters={noop}
        grid={
          <LeaderboardGridWithLoadingLine legend>
            <div role="grid" />
          </LeaderboardGridWithLoadingLine>
        }
        footer={<div data-testid="leaderboard-footer" />}
      />
    </main>
  );
}

let client;
let dimensions;
let observers;

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(axios, "get").mockResolvedValue({ data: { result: [] } });
  observers = [];
  dimensions = {
    width: 640,
    height: 720,
    footerTop: 690,
    tableBottom: 690,
    barBottom: 682,
    barHeight: 152,
  };
  vi.stubGlobal(
    "ResizeObserver",
    class {
      elements = new Set();
      constructor(callback) {
        this.callback = callback;
        observers.push(this);
      }
      observe(element) {
        this.elements.add(element);
      }
      disconnect() {
        this.elements.clear();
      }
    },
  );
  vi.spyOn(HTMLElement.prototype, "offsetHeight", "get").mockImplementation(
    function () {
      return this.dataset.testid === "selection-bar" ? dimensions.barHeight : 0;
    },
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      const { width, height, footerTop, tableBottom, barBottom, barHeight } =
        dimensions;
      if (this.id === "main-content") return rect(0, 40, width, height);
      if (this.dataset.testid === "selection-bar")
        return rect(16, barBottom - barHeight, width - 16, barBottom);
      if (this.firstElementChild?.dataset.testid === "lb-loading-slot")
        return rect(12, 320, width - 12, tableBottom);
      if (this.dataset.testid === "leaderboard-footer")
        return rect(12, footerTop, width - 12, footerTop + 26);
      return rect(0, 0, 0, 0);
    },
  );
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  document.body.style.removeProperty(SELECTION_GUTTER_VAR);
});

function mount(width = 640, height = 720) {
  dimensions.width = width;
  dimensions.height = height;
  dimensions.footerTop = height - 30;
  dimensions.tableBottom = height - 30;
  dimensions.barBottom = height - 38;
  vi.stubGlobal("innerHeight", height);
  vi.stubGlobal("matchMedia", (query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches:
        (!min || width >= Number(min[1])) && (!max || width <= Number(max[1])),
      addListener: noop,
      removeListener: noop,
      addEventListener: noop,
      removeEventListener: noop,
    };
  });
  render(
    <QueryClientProvider client={client}>
      <Board />
    </QueryClientProvider>,
  );
}

const bar = () => screen.getByTestId("selection-bar");
const footer = () => screen.getByTestId("leaderboard-footer");
const gridContainer = () => footer().parentElement;

function triggerResize(element) {
  act(() => {
    observers.forEach((observer) => {
      if (observer.elements.has(element)) observer.callback();
    });
  });
}

describe("Experiments grid room with wrapped selection bar", () => {
  it("adds the selection bar gutter to the grid container minimum height at 640 px and up to 1439 px", () => {
    mount(640, 720);
    const gutter = reservePx();
    expect(gutter).toBeGreaterThanOrEqual(dimensions.barHeight);

    for (const width of [640, 768, 1280, 1439]) {
      const declared = propAt(gridContainer(), "min-height", width);
      expect(declared).toContain(SELECTION_GUTTER_VAR);
      const minHeight = cssPx(resolveVars(declared), width);
      expect(minHeight - gutter).toBeGreaterThanOrEqual(280);
    }
  });

  it("grows the grid minimum height as the selection bar wraps taller and resets when cleared", () => {
    mount(640, 720);
    const firstGutter = reservePx();
    const firstMinHeight = cssPx(
      resolveVars(propAt(gridContainer(), "min-height", 640)),
      640,
    );

    dimensions.barHeight = 204;
    triggerResize(bar());
    const tallerGutter = reservePx();
    expect(tallerGutter).toBeGreaterThan(firstGutter);

    const tallerMinHeight = cssPx(
      resolveVars(propAt(gridContainer(), "min-height", 640)),
      640,
    );
    expect(tallerMinHeight).toBeGreaterThan(firstMinHeight);
    expect(tallerMinHeight - tallerGutter).toBeGreaterThanOrEqual(280);

    fireEvent.click(screen.getByRole("button", { name: /^Clear\b/ }));
    expect(screen.queryByTestId("selection-bar")).toBeNull();
    expect(reservePx()).toBe(0);
    expect(
      cssPx(resolveVars(propAt(gridContainer(), "min-height", 640)), 640),
    ).toBe(280);
  });

  it("leaves the grid container layout unchanged above 1439 px", () => {
    mount(1440, 900);
    expect(reservePx()).toBeGreaterThan(0);

    for (const width of [1440, 1920]) {
      const declared = propAt(gridContainer(), "min-height", width);
      expect(declared).toBe("280px");
      expect(declared).not.toContain(SELECTION_GUTTER_VAR);
    }
  });

  it("updates the bar bottom offset when the taller grid container pushes the footer out of view", () => {
    mount(640, 720);
    expect(rulesOf(bar()).base?.bottom).toMatch(/^max\(38px,/);

    dimensions.footerTop = 860;
    dimensions.tableBottom = 860;
    triggerResize(gridContainer());

    expect(rulesOf(bar()).base?.bottom).toMatch(/^max\(16px,/);
  });
});
