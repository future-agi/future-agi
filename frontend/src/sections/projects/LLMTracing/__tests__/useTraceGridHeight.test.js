import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import useTraceGridHeight from "../useTraceGridHeight";

afterEach(() => {
  vi.unstubAllGlobals();
  document.querySelector("#grid-height-fixture")?.remove();
});

function buildFixture() {
  const scrollParent = document.createElement("main");
  scrollParent.id = "grid-height-fixture";
  const chart = document.createElement("div");
  const gridParent = document.createElement("div");
  const grid = document.createElement("div");
  gridParent.append(grid);
  scrollParent.append(chart, gridParent);
  document.body.append(scrollParent);
  return { chart, grid, scrollParent };
}

describe("trace grid viewport height", () => {
  it("reserves pager room when a chart pushes the grid down after load", () => {
    const { chart, grid } = buildFixture();
    vi.stubGlobal("innerHeight", 900);
    let gridTop = 430;
    grid.getBoundingClientRect = () => ({ top: gridTop });

    const observe = vi.fn();
    const disconnect = vi.fn();
    let notifyResize;
    vi.stubGlobal("ResizeObserver", function MockResizeObserver(notify) {
      notifyResize = notify;
      return { observe, disconnect };
    });

    const ref = { current: grid };
    const { result, unmount } = renderHook(() => useTraceGridHeight(ref, true));
    expect(result.current).toBe(454);
    expect(observe).toHaveBeenCalledWith(chart, { box: "border-box" });

    gridTop = 650;
    act(() => notifyResize());
    // Even with less than 320px remaining, the list ends inside the window.
    expect(gridTop + result.current).toBe(884);

    unmount();
    expect(disconnect).toHaveBeenCalled();
  });

  it("fits the pager above the dashboard's reserved bottom space", () => {
    const { grid, scrollParent } = buildFixture();
    vi.stubGlobal("innerHeight", 900);
    scrollParent.getBoundingClientRect = () => ({ top: 50 });
    Object.defineProperty(scrollParent, "clientHeight", { value: 800 });
    scrollParent.style.paddingBottom = "24px";
    scrollParent.style.overflowY = "auto";
    grid.getBoundingClientRect = () => ({ top: 600 });

    const ref = { current: grid };
    const { result } = renderHook(() => useTraceGridHeight(ref, true));
    expect(result.current).toBe(210);
  });

  it("does not grow the grid on a resize while the page is scrolled down", () => {
    const { grid, scrollParent } = buildFixture();
    vi.stubGlobal("innerHeight", 900);
    grid.getBoundingClientRect = () => ({ top: 650 - scrollParent.scrollTop });

    const ref = { current: grid };
    const { result } = renderHook(() => useTraceGridHeight(ref, true));
    expect(result.current).toBe(234);
    scrollParent.scrollTop = 100;
    act(() => window.dispatchEvent(new Event("resize")));
    expect(result.current).toBe(234);
  });
});
