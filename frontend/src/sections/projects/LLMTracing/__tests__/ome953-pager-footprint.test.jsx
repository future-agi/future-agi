import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import PropTypes from "prop-types";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FAB_GUTTER_VAR } from "src/sections/common/ux/useFabGutter";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";
import CursorGridPagination from "../CursorGridPagination";
import LLMTracingView from "../LLMTracingView";

// Keep the Trace view, graph host, grid wrapper, and pager real. Replace only
// the lazy graph content and the AG Grid body, which does not lay out in jsdom.
vi.mock("../GraphSection/PrimaryGraph", async () => {
  await new Promise((resolve) => setTimeout(resolve, 3200));
  return { default: () => <div data-testid="primary-graph" /> };
});
vi.mock("src/components/content-skeleton", () => ({
  default: () => <div data-testid="graph-placeholder" />,
}));
vi.mock("ag-grid-react", async (importOriginal) => ({
  ...(await importOriginal()),
  AgGridReact: React.forwardRef(function GridBody() {
    return <div data-testid="trace-grid-body" />;
  }),
}));
vi.mock("../SpanGrid", () => ({
  default: React.forwardRef(function SpanGridStub() {
    return null;
  }),
}));
vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("../ObserveToolbar", () => ({
  default: React.forwardRef(function ToolbarStub() {
    return null;
  }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/contexts/WorkspaceContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/api/project/project-detail", async (importOriginal) => {
  const data = { source: "observe" };
  return {
    ...(await importOriginal()),
    useGetProjectDetails: () => ({ data }),
  };
});
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(() => new Promise(() => {})), post: vi.fn() },
  readQuery: vi.fn(() => new Promise(() => {})),
}));

const theme = createTheme({ palette: palette("light") });

const NEXT = '[aria-label="Next page"]';
const FAB = '[aria-label="Ask the AI assistant"]';
const HINT = '[data-hint="falcon-ask-ai"]';
const bounds = (left, top, right, bottom) =>
  new DOMRect(left, top, right - left, bottom - top);
const overlaps = (a, b) =>
  Math.max(a.left, b.left) < Math.min(a.right, b.right) &&
  Math.max(a.top, b.top) < Math.min(a.bottom, b.bottom);

let frames;
let observers;

beforeEach(() => {
  frames = new Map();
  observers = new Set();
  let frame = 0;
  vi.stubGlobal("requestAnimationFrame", (run) => {
    frame += 1;
    frames.set(frame, run);
    return frame;
  });
  vi.stubGlobal("cancelAnimationFrame", (id) => frames.delete(id));
  // The grids read the phone breakpoint with useMediaQuery. restoreAllMocks()
  // after each test clears the setup file's matchMedia mock, so stub it here.
  vi.stubGlobal("matchMedia", (media) => ({
    matches: false,
    media,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      elements = new Set();

      constructor(run) {
        this.run = run;
        observers.add(this);
      }

      observe(el) {
        this.elements.add(el);
      }

      unobserve(el) {
        this.elements.delete(el);
      }

      disconnect() {
        observers.delete(this);
      }
    },
  );
  document.body.style.setProperty(FAB_GUTTER_VAR, "56px");
});

afterEach(() => {
  cleanup();
  document.body.style.removeProperty(FAB_GUTTER_VAR);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function flushFrames() {
  const pending = [...frames.values()];
  frames.clear();
  pending.forEach((run) => run());
}

function resize(el) {
  observers.forEach(({ elements, run }) => {
    if (elements.has(el)) run([{ target: el }]);
  });
}

function Pager({ onPageChange = vi.fn() }) {
  return (
    <CursorGridPagination
      page={2}
      pageSize={25}
      hasMore
      provenNext
      rowCount={25}
      onPageChange={onPageChange}
      onPageSizeChange={vi.fn()}
    />
  );
}

Pager.propTypes = { onPageChange: PropTypes.func };

function padBottom(footer, width) {
  const value =
    footer.style.paddingBottom || rulesOf(footer).base["padding-bottom"];
  return cssPx(value.replace(`var(${FAB_GUTTER_VAR}, 0px)`, "56px"), width);
}

// jsdom has no layout. The grid end and the horizontal scroll offset set the
// footer's position; the actual footer styles determine where its last item sits.
function layout({ width, height, right, bottom, gridTop = () => 0 }) {
  vi.stubGlobal("innerWidth", width);
  vi.stubGlobal("innerHeight", height);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      if (this.matches(FAB))
        return bounds(width - 52, height - 56, width - 12, height - 16);
      if (this.matches(HINT))
        return bounds(width - 186, height - 52, width - 60, height - 16);
      if (this.querySelector(':scope > [data-testid="trace-grid-body"]')) {
        return bounds(
          16,
          gridTop(),
          right(),
          gridTop() + (parseFloat(getComputedStyle(this).height) || 568),
        );
      }
      if (this.matches("main, [data-testid=sessions-scroller]"))
        return bounds(0, 0, width, height);
      const next = this.matches(NEXT)
        ? this
        : this.querySelector(
            ':scope > .MuiStack-root > [aria-label="Next page"], :scope > [aria-label="Next page"]',
          );
      if (!next) return new DOMRect();
      const controls = next.parentElement;
      const footer = controls.parentElement;
      const y = bottom(footer);
      if (this === footer || this === footer.parentElement) {
        return bounds(
          right() - width + 16,
          y - 52 - padBottom(footer, width),
          right(),
          y,
        );
      }
      const nextBottom = y - padBottom(footer, width);
      const nextRight =
        right() -
        19 -
        (parseFloat(
          controls.style.paddingInlineEnd || controls.style.paddingRight,
        ) || 0);
      if (this === next)
        return bounds(nextRight - 63, nextBottom - 32, nextRight, nextBottom);
      if (this === controls)
        return bounds(
          nextRight - 240,
          nextBottom - 32,
          right() - 19,
          nextBottom,
        );
      return new DOMRect();
    },
  );
}

const rect = (selector) =>
  document.querySelector(selector).getBoundingClientRect();

describe("list pagination beside the floating assistant", () => {
  it.each([
    [1440, 900],
    [390, 844],
  ])(
    "keeps Next visible mid-scroll and at the end of tall Traces at %ix%i",
    (width, height) => {
      let footerBottom = height + 155;
      layout({
        width,
        height,
        right: () => width - 10,
        bottom: () => footerBottom,
      });
      const onPageChange = vi.fn();
      render(
        <>
          <button aria-label="Ask the AI assistant" />
          <main>
            <Pager onPageChange={onPageChange} />
          </main>
        </>,
      );
      const main = document.querySelector("main");
      for (const y of [height + 16, height - 16]) {
        footerBottom = y;
        fireEvent.scroll(main);
        act(flushFrames);
        expect(rect(NEXT).top).toBeLessThan(height);
        expect(overlaps(rect(NEXT), rect(FAB))).toBe(false);
      }
      fireEvent.click(screen.getByRole("button", { name: "Next page" }));
      expect(onPageChange).toHaveBeenCalledWith(3);
    },
  );

  it("keeps Next reachable when a 360px Sessions list scrolls sideways", () => {
    let right = 450;
    layout({ width: 360, height: 780, right: () => right, bottom: () => 796 });
    const onPageChange = vi.fn();
    render(
      <>
        <button aria-label="Ask the AI assistant" />
        <main>
          <div data-testid="sessions-scroller" style={{ overflowX: "auto" }}>
            <Pager onPageChange={onPageChange} />
          </div>
        </main>
      </>,
    );
    expect(rect(NEXT).left).toBeGreaterThan(360);
    right = 356;
    fireEvent.scroll(screen.getByTestId("sessions-scroller"), {
      target: { scrollLeft: 94 },
    });
    act(flushFrames);
    expect(rect(NEXT).left).toBeGreaterThanOrEqual(0);
    expect(overlaps(rect(NEXT), rect(FAB))).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(onPageChange).toHaveBeenCalledWith(3);
  });

  it("clears the full Next target at the last trace row on a 768×1024 tablet", async () => {
    layout({ width: 768, height: 1024, right: () => 752, bottom: () => 1040 });
    render(
      <>
        <button aria-label="Ask the AI assistant" />
        <main>
          <Pager />
        </main>
      </>,
    );
    const next = screen.getByRole("button", { name: "Next page" });
    act(() => {
      resize(next);
      flushFrames();
    });
    expect(overlaps(rect(NEXT), rect(FAB))).toBe(false);
    expect(rect(NEXT).width).toBe(63);
    expect(rect(NEXT).right).toBeLessThan(rect(FAB).left);
    const insetRight = rect(NEXT).right;
    act(() => {
      resize(next);
      flushFrames();
    });
    expect(rect(NEXT).right).toBe(insetRight);

    await act(async () => {
      document.querySelector(FAB).setAttribute("aria-hidden", "true");
    });
    act(flushFrames);
    expect(rect(NEXT).right).toBe(733);
  });

  it.each([50, 78])(
    "leaves only normal padding on a %ivh embedded grid above the assistant",
    (vh) => {
      layout({
        width: 1024,
        height: 1000,
        right: () => 1010,
        bottom: () => 60 + vh * 10,
      });
      render(
        <>
          <button aria-label="Ask the AI assistant" />
          <main>
            <div style={{ height: `${vh}vh` }}>
              <Pager />
            </div>
          </main>
        </>,
      );
      const next = screen.getByRole("button", { name: "Next page" });
      const footer = next.parentElement.parentElement;
      expect(padBottom(footer, 1024)).toBe(8);
      expect(rect(NEXT).right).toBe(991);
    },
  );

  it("refits the production Trace grid when the lazy graph grows after three seconds", async () => {
    const gridTop = () => (screen.queryByTestId("primary-graph") ? 440 : 260);
    layout({
      width: 390,
      height: 844,
      right: () => 352,
      // The footer ends where the grid wrapper ends, also when TraceGrid nests
      // the pager in its own non-shrinking box.
      bottom: (footer) => {
        let wrapper = footer.parentElement;
        while (
          wrapper &&
          !wrapper.querySelector(':scope > [data-testid="trace-grid-body"]')
        ) {
          wrapper = wrapper.parentElement;
        }
        return (wrapper ?? footer.parentElement).getBoundingClientRect().bottom;
      },
      gridTop,
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/observe/project-1/llm-tracing"]}>
          <Routes>
            <Route
              path="/observe/:observeId/llm-tracing"
              element={
                <main>
                  <button aria-label="Ask the AI assistant" />
                  <div data-hint="falcon-ask-ai">Ask AI</div>
                  <ThemeProvider theme={theme}>
                    <LLMTracingView />
                  </ThemeProvider>
                </main>
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const placeholder = screen
      .getAllByTestId("graph-placeholder")
      .find((el) => getComputedStyle(el.parentElement).height === "120px");
    const graph = placeholder.parentElement.parentElement;
    const grid = screen.getAllByTestId("trace-grid-body")[0].parentElement;
    const next = grid.querySelector(NEXT);
    expect(grid).toBeVisible();
    expect(getComputedStyle(grid).height).toBe("568px");
    await act(async () => {
      await import("../GraphSection/PrimaryGraph");
    });
    const loaded = screen.getByTestId("primary-graph");
    expect(loaded.parentElement).toBe(graph);
    expect(getComputedStyle(grid).height).toBe("568px");
    act(() => resize(graph));
    expect(getComputedStyle(grid).height).toBe("388px");
    // A real ResizeObserver delivers the pager's parent resize after the refit.
    act(() => {
      resize(grid);
      flushFrames();
    });
    expect(next.getBoundingClientRect().bottom).toBeLessThan(844);
    expect(overlaps(next.getBoundingClientRect(), rect(HINT))).toBe(false);
    expect(next.getBoundingClientRect().right).toBeLessThan(rect(HINT).left);
  });
});
