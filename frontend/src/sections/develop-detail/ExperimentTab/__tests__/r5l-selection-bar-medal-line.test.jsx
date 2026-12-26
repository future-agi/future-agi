import React, { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { LeaderboardGridWithLoadingLine } from "../numbersLoading";
import SelectionBar, { SELECTION_GUTTER_VAR } from "../SelectionBar";

const runs = [1, 2].map((n) => ({
  run_id: `run-${n}`,
  label: `#${n}`,
  experiment_id: "experiment",
  status: "Completed",
  dataset_version: { id: "snapshot", number: 1 },
  progress: { done: 4, total: 4 },
  success_rate: { passed: n, total: 4 },
}));

const noop = () => {};
const reserve = () =>
  document.body.style.getPropertyValue(SELECTION_GUTTER_VAR);
const bar = () => screen.getByRole("toolbar", { name: "2 runs selected" });
const legend = () => screen.getByTestId("lb-legend");
const gridSlot = () => screen.getByTestId("lb-loading-slot").parentElement;
const rect = (left, top, right, bottom) => ({
  left,
  top,
  right,
  bottom,
  width: right - left,
  height: bottom - top,
});
const intersects = (a, b) =>
  a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

function Board() {
  const [selected, setSelected] = useState(runs);
  return (
    <main id="main-content">
      {selected.length > 0 && (
        <SelectionBar
          selected={selected}
          allRuns={runs}
          datasetId="dataset"
          navigate={noop}
          onPin={noop}
          onRerun={noop}
          onDelete={noop}
          onCancel={() => setSelected([])}
        />
      )}
      <LeaderboardGridWithLoadingLine legend>
        <div role="grid" />
      </LeaderboardGridWithLoadingLine>
      <div data-testid="leaderboard-footer" />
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
  dimensions = { bottom: 900, tableBottom: 872, barBottom: 864, barHeight: 64 };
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
      const { bottom, tableBottom, barBottom, barHeight } = dimensions;
      if (this.id === "main-content") return rect(100, 0, 1000, bottom);
      if (this.dataset.testid === "selection-bar")
        return rect(250, barBottom - barHeight, 800, barBottom);
      if (this.firstElementChild?.dataset.testid === "lb-loading-slot")
        return rect(100, 130, 1000, tableBottom);
      if (this.dataset.testid === "leaderboard-footer")
        return rect(100, tableBottom, 1000, bottom);
      if (this.dataset.testid === "lb-legend") {
        // jsdom doesn't lay out the flex column or resolve custom properties.
        // Apply the emitted relative inset to the unshifted legend rect.
        const top = window.getComputedStyle(this).top;
        const shift = top.includes(SELECTION_GUTTER_VAR)
          ? -(parseFloat(reserve()) || 0)
          : 0;
        return rect(100, tableBottom - 20 + shift, 500, tableBottom + shift);
      }
      return rect(0, 0, 0, 0);
    },
  );
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function mount(width, height) {
  dimensions.bottom = height;
  dimensions.tableBottom = height - 28;
  dimensions.barBottom = height - 36;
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

function resize(element) {
  act(() => {
    observers.forEach((observer) => {
      if (observer.elements.has(element)) observer.callback();
    });
  });
}

function expectClearance() {
  const { bottom } = gridSlot().getBoundingClientRect();
  const barRect = bar().getBoundingClientRect();
  const legendRect = legend().getBoundingClientRect();
  expect(parseFloat(reserve())).toBeGreaterThanOrEqual(barRect.height);
  expect(intersects(legendRect, barRect)).toBe(false);
  expect(parseFloat(reserve())).toBe(
    Math.max(barRect.height, bottom - barRect.top) + 8,
  );
  expect(legendRect.bottom).toBeLessThanOrEqual(barRect.top - 8);
}

describe("Medal help stays clear of the floating selection bar", () => {
  it.each([
    [1440, 900],
    [768, 1024],
  ])("keeps the legend above two selected runs at %i px", (width, height) => {
    mount(width, height);
    expectClearance();
    fireEvent.click(screen.getByRole("button", { name: /^Clear\b/ }));
    expect(screen.queryByTestId("selection-bar")).toBeNull();
    expect(reserve()).toBe("");
    expect(legend().getBoundingClientRect().bottom).toBe(height - 28);
  });

  it("re-measures when the bar wraps or the scroller shrinks", () => {
    mount(768, 1024);
    dimensions.barHeight = 114;
    resize(bar());
    expectClearance();
    dimensions.tableBottom -= 22;
    resize(gridSlot());
    expectClearance();
  });

  it("re-measures when a scroll moves the table without resizing it", () => {
    mount(768, 1024);
    expectClearance();
    // Scrolling back up moves the table, legend and footer down by 24 px.
    dimensions.tableBottom += 24;
    dimensions.bottom += 24;
    act(() => {
      document
        .getElementById("main-content")
        .dispatchEvent(new Event("scroll"));
    });
    expectClearance();
  });

  it("retains the existing phone gutter", () => {
    mount(390, 844);
    expect(reserve()).toBe(`${dimensions.barHeight + 16}px`);
  });
});
