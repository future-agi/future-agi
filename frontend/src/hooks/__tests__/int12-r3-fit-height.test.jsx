// Step 30 (INT12 r3): at 1440x900 the trace list's pager ("Viewing 7/7 rows",
// Results per page, Back / Next) started below the fold. The grid sizes itself
// with useFitHeight from where it starts, but it only re-measured when its
// own wrapper resized. The chart above it loads later and pushes the grid
// down without resizing that wrapper, so the old height stood and the pager
// slid off screen. The grid now re-measures when any box around it changes
// size, so the pager stays inside the window after the chart arrives.
import React, { useRef } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { act, render, screen } from "@testing-library/react";
import useFitHeight from "src/hooks/use-fit-height";

const observers = [];
class FakeResizeObserver {
  constructor(cb) {
    this.cb = cb;
    this.targets = new Set();
    observers.push(this);
  }
  observe(el) {
    this.targets.add(el);
  }
  unobserve(el) {
    this.targets.delete(el);
  }
  disconnect() {
    this.targets.clear();
  }
}

function resize(el) {
  observers
    .filter((o) => o.targets.has(el))
    .forEach((o) => o.cb([{ target: el }]));
}

let gridTop = 300;

function Grid() {
  const ref = useRef(null);
  const height = useFitHeight(ref);
  return (
    <div data-testid="page">
      <div data-testid="chart" />
      <div data-testid="wrapper">
        <div
          ref={(el) => {
            ref.current = el;
            if (el) {
              el.getBoundingClientRect = () => ({ top: gridTop });
            }
          }}
          data-testid="grid"
          data-height={height ?? ""}
        />
      </div>
    </div>
  );
}

describe("trace list grid keeps its pager inside a 900px window", () => {
  const realRO = globalThis.ResizeObserver;
  const realHeight = window.innerHeight;
  beforeEach(() => {
    observers.length = 0;
    gridTop = 300;
    globalThis.ResizeObserver = FakeResizeObserver;
    window.innerHeight = 900;
  });
  afterEach(() => {
    globalThis.ResizeObserver = realRO;
    window.innerHeight = realHeight;
  });

  it("fits the grid to the window from where it starts", () => {
    render(<Grid />);
    expect(screen.getByTestId("grid").dataset.height).toBe(
      String(900 - 300 - 16),
    );
  });

  it("shrinks the grid when the chart above loads and pushes it down", () => {
    render(<Grid />);
    gridTop = 360;
    act(() => resize(screen.getByTestId("page")));
    expect(screen.getByTestId("grid").dataset.height).toBe(
      String(900 - 360 - 16),
    );
  });
});
