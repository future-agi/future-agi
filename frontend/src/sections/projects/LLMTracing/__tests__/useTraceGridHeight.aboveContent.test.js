import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import useTraceGridHeight from "../useTraceGridHeight";

let frames;

beforeEach(() => {
  frames = new Map();
  let nextFrame = 0;
  vi.stubGlobal("innerHeight", 900);
  vi.stubGlobal("requestAnimationFrame", (callback) => {
    const id = ++nextFrame;
    frames.set(id, callback);
    return id;
  });
  vi.stubGlobal("cancelAnimationFrame", (id) => frames.delete(id));
});

afterEach(() => {
  vi.unstubAllGlobals();
  document.querySelector("#grid-above-fixture")?.remove();
});

function flushFrames() {
  const pending = [...frames.values()];
  frames.clear();
  pending.forEach((callback) => callback());
}

// main > [header, pane > gridParent > grid]; the grid's top follows the
// header's height and any notice placed before the pane.
function buildFixture() {
  const main = document.createElement("main");
  main.id = "grid-above-fixture";
  const header = document.createElement("header");
  header.textContent = "Observe project";
  const pane = document.createElement("section");
  const gridParent = document.createElement("div");
  const grid = document.createElement("div");
  gridParent.append(grid);
  pane.append(gridParent);
  main.append(header, pane);
  document.body.append(main);

  const layout = { headerHeight: 0, notice: null, noticeHeight: 0 };
  grid.getBoundingClientRect = () => ({
    top:
      400 +
      layout.headerHeight +
      (layout.notice?.isConnected ? layout.noticeHeight : 0),
  });
  return { grid, header, layout, main, pane };
}

describe("trace grid height with content above the Observe scroll pane", () => {
  it("refits when a notice is inserted above the pane and when it leaves", async () => {
    const { grid, layout, pane } = buildFixture();
    const { result } = renderHook(() =>
      useTraceGridHeight({ current: grid }, true),
    );
    expect(result.current).toBe(484);

    const notice = document.createElement("aside");
    layout.notice = notice;
    layout.noticeHeight = 48;
    await act(async () => {
      pane.before(notice);
    });
    act(flushFrames);
    expect(result.current).toBe(436);

    await act(async () => {
      notice.remove();
    });
    act(flushFrames);
    expect(result.current).toBe(484);
  });

  it("refits when the header above the pane changes only its padding", async () => {
    const { grid, header, layout } = buildFixture();
    const { result } = renderHook(() =>
      useTraceGridHeight({ current: grid }, true),
    );
    expect(result.current).toBe(484);

    layout.headerHeight = 40;
    await act(async () => {
      header.style.paddingBottom = "40px";
    });
    act(flushFrames);
    expect(result.current).toBe(444);
  });

  it("refits when text above the pane is edited in place", async () => {
    const { grid, header, layout } = buildFixture();
    const { result } = renderHook(() =>
      useTraceGridHeight({ current: grid }, true),
    );

    layout.headerHeight = 24;
    await act(async () => {
      header.firstChild.data = "Observe project with a much longer name";
    });
    act(flushFrames);
    expect(result.current).toBe(460);
  });

  it("ignores row updates inside the grid itself", async () => {
    const { grid } = buildFixture();
    renderHook(() => useTraceGridHeight({ current: grid }, true));

    await act(async () => {
      grid.append(document.createElement("div"));
    });
    expect(frames.size).toBe(0);
  });

  it("stops watching after unmount", async () => {
    const { grid, header } = buildFixture();
    const { unmount } = renderHook(() =>
      useTraceGridHeight({ current: grid }, true),
    );
    unmount();

    await act(async () => {
      header.style.paddingBottom = "40px";
      header.firstChild.data = "Renamed";
    });
    expect(frames.size).toBe(0);
  });

  it("refits on a border-box-only resize above the pane, also for a notice inserted higher up", async () => {
    const observers = new Set();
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
    // Only border-box observers hear about padding or border growth.
    const borderBoxResize = (target) =>
      observers.forEach(({ targets, callback }) => {
        if (targets.get(target) === "border-box") callback([{ target }]);
      });

    const { grid, header, layout, main } = buildFixture();
    const shell = document.createElement("div");
    main.before(shell);
    shell.append(main);
    shell.id = "grid-above-fixture-shell";
    const { result } = renderHook(() =>
      useTraceGridHeight({ current: grid }, true),
    );
    expect(result.current).toBe(484);

    // A stylesheet change grows the header's padding: no attribute changes.
    layout.headerHeight = 40;
    act(() => borderBoxResize(header));
    expect(result.current).toBe(444);

    // A banner inserted before main, outside the pane's own parent.
    const notice = document.createElement("aside");
    layout.notice = notice;
    layout.noticeHeight = 0;
    await act(async () => {
      main.before(notice);
    });
    act(flushFrames);
    expect(result.current).toBe(444);
    layout.noticeHeight = 24;
    act(() => borderBoxResize(notice));
    expect(result.current).toBe(420);
    shell.remove();
  });
});
