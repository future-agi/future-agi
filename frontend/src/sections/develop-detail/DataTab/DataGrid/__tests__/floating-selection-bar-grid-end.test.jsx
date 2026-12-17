import { readFileSync } from "node:fs";
import { cwd } from "node:process";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Button } from "@mui/material";
import { act, render, screen } from "src/utils/test-utils";
import FloatingSelectionBar, {
  GRID_SHELL_ID,
  SELECTION_BAR_SPACE,
  gridEndClearOfSelectionBarSx,
} from "../FloatingSelectionBar";

// At 1440 the floating bulk bar (64 px tall, floating over the grid's
// bottom) hid the last rows even with the grid scrolled to the end. While
// the bar is shown, the grid now keeps room under its last row equal to the
// bar's measured height plus a margin. Below sm the bar docks under the grid
// instead and nothing is reserved.

function mediaAt(width) {
  return (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    return {
      matches:
        (!max || width <= Number(max[1])) && (!min || width >= Number(min[1])),
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  };
}

const originalMatchMedia = window.matchMedia;
const originalResizeObserver = window.ResizeObserver;
const heightDescriptor = Object.getOwnPropertyDescriptor(
  HTMLElement.prototype,
  "offsetHeight",
);

let barHeight = 64;
let observers = [];
let observed = [];

function setUp(width) {
  window.matchMedia = vi.fn().mockImplementation(mediaAt(width));
  // jsdom has no layout: the bar reports the height it has at 1440.
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", {
    configurable: true,
    get() {
      return this.getAttribute?.("aria-label") === "Selected rows actions"
        ? barHeight
        : 0;
    },
  });
  observers = [];
  observed = [];
  window.ResizeObserver = class {
    constructor(cb) {
      this.cb = cb;
      observers.push(this);
    }
    observe(el) {
      observed.push(el);
    }
    unobserve() {}
    disconnect() {}
  };
}

afterEach(() => {
  window.matchMedia = originalMatchMedia;
  window.ResizeObserver = originalResizeObserver;
  if (heightDescriptor) {
    Object.defineProperty(
      HTMLElement.prototype,
      "offsetHeight",
      heightDescriptor,
    );
  }
  barHeight = 64;
});

const shell = () => document.getElementById(GRID_SHELL_ID);
const reserved = () =>
  parseFloat(shell().style.getPropertyValue(SELECTION_BAR_SPACE) || "0");

function renderGrid({ shown = true } = {}) {
  const ui = (on) => (
    <div id={GRID_SHELL_ID} style={{ position: "relative" }}>
      <div className="ag-body-viewport" />
      {on && (
        <FloatingSelectionBar>
          <div>
            <Button size="small">Download all rows…</Button>
          </div>
        </FloatingSelectionBar>
      )}
    </div>
  );
  const view = render(ui(shown));
  return { ...view, show: (on) => view.rerender(ui(on)) };
}

describe("Grid end stays clear of the floating selection bar", () => {
  it.each([1440, 768])(
    "reserves at least the bar's height under the last row at %i",
    (width) => {
      setUp(width);
      renderGrid();
      expect(
        screen.getByRole("region", { name: "Selected rows actions" }),
      ).toBeInTheDocument();
      expect(reserved()).toBeGreaterThanOrEqual(barHeight);
      // With a margin, so the last row is not flush against the bar.
      expect(reserved()).toBeGreaterThan(barHeight);
    },
  );

  it("also covers the gap when the bar floats above the bottom of the grid body", () => {
    setUp(1440);
    // As measured at 1440: the body ends at y803, the bar spans y728-792.
    const rect = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(function () {
        if (this.classList.contains("ag-body-viewport"))
          return { top: 131, bottom: 803, left: 0, right: 0, height: 672 };
        if (this.getAttribute("aria-label") === "Selected rows actions")
          return { top: 728, bottom: 792, left: 0, right: 0, height: 64 };
        return { top: 0, bottom: 0, left: 0, right: 0, height: 0 };
      });
    renderGrid();
    // The last row must end above y728: 803 - 728 = 75 px, plus a margin.
    expect(reserved()).toBeGreaterThan(75);
    rect.mockRestore();
  });

  it("follows the bar's height when its actions wrap onto more lines", () => {
    setUp(768);
    renderGrid();
    const before = reserved();
    barHeight = 104;
    act(() => observers.forEach((o) => o.cb([])));
    expect(reserved()).toBeGreaterThan(barHeight);
    expect(reserved()).toBeGreaterThan(before);
  });

  it("re-measures when the grid body itself resizes", () => {
    setUp(1440);
    renderGrid();
    expect(observed).toContain(document.querySelector(".ag-body-viewport"));
  });

  it("gives the room back when the bar goes away", () => {
    setUp(1440);
    const { show } = renderGrid();
    expect(reserved()).toBeGreaterThan(0);
    show(false);
    expect(shell().style.getPropertyValue(SELECTION_BAR_SPACE)).toBe("");
  });

  it("reserves nothing on a phone, where the bar docks under the grid", () => {
    setUp(390);
    renderGrid();
    expect(shell().style.getPropertyValue(SELECTION_BAR_SPACE)).toBe("");
  });

  it("pads the grid's scrolling body and its own scrollbar by that room, in the grid shell", () => {
    expect(gridEndClearOfSelectionBarSx).toEqual({
      "& .ag-body-viewport, & .ag-body-vertical-scroll-viewport": {
        paddingBottom: `var(${SELECTION_BAR_SPACE}, 0px)`,
      },
    });
    const shellSource = readFileSync(
      `${cwd()}/src/sections/develop-detail/DataTab/DevelopDataV2.jsx`,
      "utf8",
    );
    expect(shellSource).toMatch(/\.\.\.gridEndClearOfSelectionBarSx/);
  });
});
