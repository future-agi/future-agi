import React, { useRef } from "react";
import { GlobalStyles } from "@mui/material";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { act, cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import CompareBlockedState from "../CompareBlockedState";
import {
  protectedToastStyles,
  useProtectedHeadingBottom,
} from "../CompareWrapperView";

vi.mock("src/components/iconify", () => ({ default: () => null }));

// OME-146 A4 (L-01 line 2): on a phone, the toast stack starts below the
// Compare runs heading's first line while the page is open, and only then.

const rect = (top, bottom, width = 40) => ({
  top,
  bottom,
  width,
  height: bottom - top,
  left: 0,
  right: width,
  x: 0,
  y: top,
});

// eslint-disable-next-line react/prop-types -- test-only heading
function Heading({ onBottom }) {
  const ref = useRef(null);
  const bottom = useProtectedHeadingBottom(ref);
  onBottom(bottom);
  return (
    <>
      {bottom != null ? (
        <GlobalStyles styles={protectedToastStyles(bottom)} />
      ) : null}
      <div ref={ref}>
        <button type="button" data-line="1">
          Back
        </button>
        <h1 data-line="1">Compare runs</h1>
        <span data-line="2">Baseline</span>
      </div>
    </>
  );
}

function stubRects() {
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function boxOf() {
      const line = this.getAttribute?.("data-line");
      if (line === "1") return rect(12, 56);
      if (line === "2") return rect(64, 100);
      return rect(0, 0, 0);
    },
  );
}

const phoneToastRules = () =>
  [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .filter((t) => t.includes(".fa-toasts-phone"));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it.each([360, 390])(
  "A4 moves the phone toast stack below Back and the title at %i px",
  async (width) => {
    vi.spyOn(window, "innerWidth", "get").mockReturnValue(width);
    stubRects();
    const seen = [];
    render(<Heading onBottom={(b) => seen.push(b)} />);
    expect(seen.at(-1)).toBe(56);
    const rules = phoneToastRules();
    expect(rules.join("\n")).toMatch(
      /top:\s*max\(calc\(env\(safe-area-inset-top,\s*0px\)\s*\+\s*8px\),\s*64px\)\s*!important/,
    );
  },
);

it("A4 leaves the default toast placement at 1440 px", () => {
  vi.spyOn(window, "innerWidth", "get").mockReturnValue(1440);
  stubRects();
  const seen = [];
  render(<Heading onBottom={(b) => seen.push(b)} />);
  expect(seen.at(-1)).toBeNull();
  expect(phoneToastRules()).toEqual([]);
});

it("A4 restores the default placement when the page closes", () => {
  vi.spyOn(window, "innerWidth", "get").mockReturnValue(390);
  stubRects();
  const view = render(<Heading onBottom={() => {}} />);
  expect(phoneToastRules()).toHaveLength(1);
  view.unmount();
  expect(phoneToastRules()).toEqual([]);
});

it("A4 restores the default placement when the window widens", () => {
  const width = vi.spyOn(window, "innerWidth", "get").mockReturnValue(390);
  stubRects();
  render(<Heading onBottom={() => {}} />);
  expect(phoneToastRules()).toHaveLength(1);
  width.mockReturnValue(1024);
  act(() => {
    window.dispatchEvent(new Event("resize"));
  });
  expect(phoneToastRules()).toEqual([]);
});

// Back and the title at a given place; the title can sit on its own line.
function stubMovingRects(place) {
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function boxOf() {
      if (this.tagName === "H1") return place.title;
      if (this.getAttribute?.("data-line") === "1") return place.back;
      if (this.getAttribute?.("data-line") === "2") return rect(120, 150);
      return rect(0, 0, 0);
    },
  );
}

// The title row as it is on the page: the title carries the marker the
// hook reads, and a notice can appear above the row inside the page.
// eslint-disable-next-line react/prop-types -- test-only heading
function PageHeading({ onBottom }) {
  const ref = useRef(null);
  onBottom(useProtectedHeadingBottom(ref));
  return (
    <div id="main">
      <div ref={ref}>
        <button type="button" data-line="1">
          Back
        </button>
        <h1 data-compare-heading-title="">Compare runs</h1>
        <span data-line="2">Baseline</span>
      </div>
    </div>
  );
}

const FAKE = [
  "setTimeout",
  "clearTimeout",
  "requestAnimationFrame",
  "cancelAnimationFrame",
];

it.each([360, 390])(
  "A4 keeps a title wrapped onto a second line inside the reservation at %i px",
  (width) => {
    vi.spyOn(window, "innerWidth", "get").mockReturnValue(width);
    stubMovingRects({ back: rect(12, 56), title: rect(64, 100, 200) });
    const seen = [];
    render(<PageHeading onBottom={(b) => seen.push(b)} />);
    expect(seen.at(-1)).toBe(100);
    const reserved = protectedToastStyles(seen.at(-1))["body .fa-toasts-phone"];
    expect(reserved.top).toContain("108px");
  },
);

it("A4 moves the phone toast stack when a notice pushes the heading down after the page opens", async () => {
  vi.useFakeTimers({ toFake: FAKE });
  vi.spyOn(window, "innerWidth", "get").mockReturnValue(390);
  const place = { back: rect(60, 104), title: rect(60, 104, 120) };
  stubMovingRects(place);
  const seen = [];
  render(<PageHeading onBottom={(b) => seen.push(b)} />);
  act(() => {
    vi.advanceTimersByTime(400);
  });
  expect(seen.at(-1)).toBe(104);
  place.back = rect(117, 161);
  place.title = rect(117, 161, 120);
  await act(async () => {
    const notice = document.createElement("div");
    notice.setAttribute("role", "status");
    notice.textContent = "Verified release X available at the last check.";
    document.getElementById("main").prepend(notice);
    await Promise.resolve();
    vi.advanceTimersByTime(60000);
  });
  expect(seen.at(-1)).toBe(161);
});

it("A4 moves the phone toast stack when the title re-wraps after the page opens", () => {
  const observers = [];
  vi.stubGlobal(
    "ResizeObserver",
    class {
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
    },
  );
  vi.useFakeTimers({ toFake: FAKE });
  vi.spyOn(window, "innerWidth", "get").mockReturnValue(390);
  const place = { back: rect(12, 56), title: rect(12, 56, 120) };
  stubMovingRects(place);
  const seen = [];
  render(<PageHeading onBottom={(b) => seen.push(b)} />);
  act(() => {
    vi.advanceTimersByTime(400);
  });
  expect(seen.at(-1)).toBe(56);
  // The row gets taller as the title moves onto the next line.
  place.title = rect(64, 100, 200);
  const row = screen.getByRole("heading", { name: "Compare runs" }).parentNode;
  act(() => {
    observers
      .filter((o) => o.targets.has(row))
      .forEach((o) => o.cb([{ target: row }], o));
    vi.advanceTimersByTime(50);
  });
  expect(seen.at(-1)).toBe(100);
});

it("A4 throttles heading re-measures on scroll to one per frame", () => {
  vi.useFakeTimers({ toFake: FAKE });
  vi.spyOn(window, "innerWidth", "get").mockReturnValue(390);
  stubMovingRects({ back: rect(12, 56), title: rect(12, 56, 120) });
  render(<PageHeading onBottom={() => {}} />);
  act(() => {
    vi.advanceTimersByTime(400);
  });
  const boxes = Element.prototype.getBoundingClientRect;
  boxes.mockClear();
  act(() => {
    for (let i = 0; i < 20; i += 1) window.dispatchEvent(new Event("scroll"));
  });
  expect(boxes.mock.calls.length).toBe(0);
  act(() => {
    vi.advanceTimersByTime(20);
  });
  expect(boxes.mock.calls.length).toBeGreaterThan(0);
  expect(boxes.mock.calls.length).toBeLessThanOrEqual(4);
});

const theme = createTheme({ palette: palette("light") });

const mediaRulesFor = (selector) =>
  [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n")
    .match(/@media[^{]*\{[^@]*/g)
    ?.filter((r) => r.includes(selector)) ?? [];

it.each([360, 390])(
  "A4 gives the blocked-state Back a 44 by 44 target at %i px",
  (width) => {
    render(
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/develop/ds-1/compare/data"]}>
          <Routes>
            <Route
              path="/dashboard/develop/:dataset/compare/data"
              element={<CompareBlockedState tab="data" nativeRunIds={[]} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    const back = screen.getByRole("button", { name: "Back" });
    expect(back).toHaveClass("MuiButton-root");
    // The phone rule's wrapper holds Back, and its query covers this width.
    const rule = mediaRulesFor(".MuiButton-root").find(
      (r) => /min-height:\s*44px/.test(r) && /min-width:\s*44px/.test(r),
    );
    expect(rule).toBeTruthy();
    const max = Number(/max-width:\s*([\d.]+)px/.exec(rule)?.[1]);
    expect(width).toBeLessThanOrEqual(max);
    const cls = /\.(css-[\w-]+)/.exec(rule)?.[1];
    expect(back.closest(`.${cls}`)).not.toBeNull();
  },
);
