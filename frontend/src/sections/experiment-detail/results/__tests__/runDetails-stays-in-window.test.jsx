/* eslint-disable react/prop-types */
// A run's details grow after they open: "Repeat: Weekly" adds the rest of the
// schedule. The popover kept the place it was opened at, and "Save schedule"
// ended below the window, out of reach even when scrolled to the end.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Runs/RunChip", () => ({
  default: ({ run }) => <span>{run.label}</span>,
}));
vi.mock("../RunSourceBlock", () => ({
  default: () => null,
  useRunWithConfig: (run) => ({ full: run }),
}));
vi.mock("src/sections/common/RunSettings/Schedule/ExperimentSchedule", () => ({
  default: () => <button type="button">Save schedule</button>,
}));

import RunDetailsPopover from "../RunDetailsPopover";

// As results_catalog.project_run sends a run.
const RUN = {
  run_id: "061d3901-f278-4763-8199-922b7248e132",
  experiment_id: "0a20d99c-2c03-493a-b46b-e904de42f121",
  experiment_name: "Prompt versions",
  label: "#14",
  status: "completed",
  task_kind: "prompt",
  kind: "execution",
  source: "native",
  progress: { status: "Completed", unit: "examples", total: 4, done: 4 },
};
// The run's chip in "Runs in this view".
const CHIP = { top: 220, bottom: 250, left: 20, right: 300 };
const chip = {
  nodeType: 1,
  ownerDocument: document,
  getBoundingClientRect: () => ({ ...CHIP, width: 280, height: 30 }),
};
// The gap Popover keeps to the edges of the window.
const GAP = 16;

let paperHeight;
let watched;
const realObserver = globalThis.ResizeObserver;
const size = (key) =>
  Object.getOwnPropertyDescriptor(HTMLElement.prototype, key);
const real = {
  offsetHeight: size("offsetHeight"),
  offsetWidth: size("offsetWidth"),
  innerHeight: window.innerHeight,
  innerWidth: window.innerWidth,
};

beforeEach(() => {
  watched = new Map();
  globalThis.ResizeObserver = class {
    constructor(callback) {
      this.callback = callback;
    }

    observe(node) {
      watched.set(node, this.callback);
    }

    unobserve(node) {
      watched.delete(node);
    }

    disconnect() {
      [...watched].forEach(([node, callback]) => {
        if (callback === this.callback) watched.delete(node);
      });
    }
  };
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    // The paper never grows over the window less both gaps; then it scrolls.
    get: () => Math.min(paperHeight, window.innerHeight - 2 * GAP),
  });
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", {
    configurable: true,
    get: () => Math.min(360, window.innerWidth - 2 * GAP),
  });
});

afterEach(() => {
  cleanup();
  globalThis.ResizeObserver = realObserver;
  Object.defineProperty(
    HTMLElement.prototype,
    "offsetHeight",
    real.offsetHeight,
  );
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", real.offsetWidth);
  window.innerHeight = real.innerHeight;
  window.innerWidth = real.innerWidth;
});

const details = (anchorEl = chip) => (
  <RunDetailsPopover anchorEl={anchorEl} onClose={() => {}} run={RUN} />
);
const save = () => screen.getByRole("button", { name: "Save schedule" });
const paper = () => save().closest(".MuiPopover-paper");
const bottom = () => parseFloat(paper().style.top) + paper().offsetHeight;
/** What the browser does when the height of what the popover holds changes. */
const growTo = (height) => {
  paperHeight = height;
  act(() => {
    [...watched].forEach(([node, callback]) => {
      if (node.contains(save())) callback();
    });
  });
};

describe("a run's details when the schedule form opens in them", () => {
  it.each([
    ["1680 x 1000", 1680, 1000],
    ["1280 x 700", 1280, 700],
    ["a phone", 360, 640],
  ])("stay inside a window of %s", (_, width, height) => {
    window.innerWidth = width;
    window.innerHeight = height;
    paperHeight = 300;
    render(details());
    expect(paper().style.top).toBe("250px");

    growTo(900);

    expect(paper().offsetHeight).toBeGreaterThan(300);
    expect(bottom()).toBeLessThanOrEqual(height - GAP);
    expect(parseFloat(paper().style.top)).toBeGreaterThanOrEqual(GAP);
  });

  it("stay under the run while they fit", () => {
    window.innerHeight = 1000;
    paperHeight = 300;
    render(details());
    growTo(600);
    expect(paper().style.top).toBe("250px");
  });

  it("are not watched any more once closed", () => {
    paperHeight = 300;
    const { unmount } = render(details());
    expect(watched.size).toBe(1);
    unmount();
    expect(watched.size).toBe(0);
  });
});
