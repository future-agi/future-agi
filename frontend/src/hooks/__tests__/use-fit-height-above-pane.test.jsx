import React, { useRef } from "react";
import PropTypes from "prop-types";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useFitHeight from "../use-fit-height";

let gridTop;
let observers;
let frames;

beforeEach(() => {
  gridTop = 400;
  observers = new Set();
  frames = new Map();
  let nextFrame = 0;
  vi.stubGlobal("innerHeight", 900);
  vi.stubGlobal("requestAnimationFrame", (callback) => {
    const id = ++nextFrame;
    frames.set(id, callback);
    return id;
  });
  vi.stubGlobal("cancelAnimationFrame", (id) => frames.delete(id));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      targets = new Map();

      constructor(callback) {
        this.callback = callback;
        observers.add(this);
      }

      observe(target, { box = "content-box" } = {}) {
        this.targets.set(target, box);
      }

      unobserve(target) {
        this.targets.delete(target);
      }

      disconnect() {
        observers.delete(this);
      }
    },
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      return new DOMRect(0, this.dataset.testid === "grid" ? gridTop : 0);
    },
  );
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function FitGrid({ observeAbove }) {
  const ref = useRef(null);
  const height = useFitHeight(ref, { observeAbove });
  return <div ref={ref} data-testid="grid" style={{ height }} />;
}

FitGrid.propTypes = { observeAbove: PropTypes.bool };

function renderObserve(observeAbove = true) {
  return render(
    <main>
      <aside data-testid="notice">Update available</aside>
      <section>
        <header data-testid="header">Observe project</header>
        <section data-testid="pane" style={{ overflow: "auto" }}>
          <div data-testid="grid-parent">
            <FitGrid observeAbove={observeAbove} />
          </div>
        </section>
        <aside data-testid="after-pane">Project details</aside>
      </section>
    </main>,
  );
}

function resize(target, { paddingOnly = false } = {}) {
  observers.forEach(({ targets, callback }) => {
    const box = targets.get(target);
    if (box && (!paddingOnly || box === "border-box")) callback([{ target }]);
  });
}

function flushFrames() {
  const pending = [...frames.values()];
  frames.clear();
  pending.forEach((callback) => callback());
}

describe("fitting a grid inside an Observe scroll pane", () => {
  it.each([
    ["header", 40],
    ["notice", 48],
  ])("refits when the %s above the pane grows by %i px", (region, growth) => {
    renderObserve();
    const grid = screen.getByTestId("grid");
    expect(grid).toHaveStyle({ height: "484px" });

    gridTop += growth;
    act(() => {
      // A padding-only resize does not notify content-box observers.
      resize(screen.getByTestId(region), { paddingOnly: region === "header" });
      flushFrames();
    });

    expect(grid).toHaveStyle({ height: `${484 - growth}px` });
  });

  it("refits when a newly inserted sibling above the pane grows", async () => {
    renderObserve();
    const grid = screen.getByTestId("grid");
    const pane = screen.getByTestId("pane");
    const sibling = document.createElement("aside");
    let siblingHeight = 0;
    vi.spyOn(sibling, "getBoundingClientRect").mockImplementation(
      () => new DOMRect(0, 0, 100, siblingHeight),
    );
    vi.spyOn(grid, "getBoundingClientRect").mockImplementation(() => {
      const offset = sibling.isConnected
        ? sibling.getBoundingClientRect().height
        : 0;
      return new DOMRect(0, gridTop + offset);
    });

    await act(async () => {
      pane.before(sibling);
    });
    act(flushFrames);
    expect(grid).toHaveStyle({ height: "484px" });

    siblingHeight = 48;
    act(() => {
      resize(sibling, { paddingOnly: true });
      flushFrames();
    });
    expect(grid).toHaveStyle({ height: "436px" });
    const [observer] = observers;
    expect(observer.targets.get(sibling)).toBe("border-box");

    await act(async () => {
      sibling.remove();
    });
    act(flushFrames);
    expect(grid).toHaveStyle({ height: "484px" });
    expect(observer.targets.has(sibling)).toBe(false);
    expect(observer.targets.get(screen.getByTestId("grid-parent"))).toBe(
      "content-box",
    );
  });

  it("refits after text moves the grid without resizing observed elements", async () => {
    renderObserve();
    const grid = screen.getByTestId("grid");
    const text = screen.getByTestId("notice").firstChild;
    expect(grid).toHaveStyle({ height: "484px" });

    // Change characterData on the existing node; don't deliver any resize.
    gridTop += 44;
    await act(async () => {
      text.data = "A new update is ready. Please refresh to continue.";
    });
    act(flushFrames);

    expect(grid).toHaveStyle({ height: "440px" });
  });

  it("does not schedule a fit for text changes after the pane", async () => {
    renderObserve();
    const text = screen.getByTestId("after-pane").firstChild;
    await act(async () => {
      text.data = "Updated project details";
    });
    expect(frames.size).toBe(0);
  });

  it("coalesces layout mutations and drops a queued refit on unmount", async () => {
    const { unmount } = renderObserve();
    await act(async () => {
      screen.getByTestId("grid").append("A row scrolled into view");
    });
    expect(frames.size).toBe(0);

    const notice = screen.getByTestId("notice");
    await act(async () => {
      notice.firstChild.data = "Checking for updates";
    });
    await act(async () => {
      notice.append("…");
    });
    expect(frames.size).toBe(1);

    unmount();
    expect(frames.size).toBe(0);
    expect(observers.size).toBe(0);
    await act(async () => {
      notice.firstChild.data = "Update complete";
    });
    expect(frames.size).toBe(0);
  });

  it("keeps the parent-resize behavior without opting in", async () => {
    renderObserve(false);
    const grid = screen.getByTestId("grid");
    const notice = screen.getByTestId("notice");
    gridTop += 40;
    await act(async () => {
      notice.firstChild.data = "Update ready";
      resize(notice);
    });
    act(flushFrames);
    expect(grid).toHaveStyle({ height: "484px" });

    act(() => resize(screen.getByTestId("grid-parent")));
    expect(grid).toHaveStyle({ height: "444px" });
  });
});
