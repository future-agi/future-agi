import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SpanGrid from "../SpanGrid";

vi.mock("ag-grid-react", async (importOriginal) => {
  const { forwardRef } = await import("react");
  return {
    ...(await importOriginal()),
    AgGridReact: forwardRef(function MockGrid() {
      return <div data-testid="span-grid-rows" />;
    }),
  };
});
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("../LLMTracingSpanDetailDrawer", () => ({ default: () => null }));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  {
    width: 1440,
    height: 900,
    mainTop: 72,
    mainBottom: 900,
    inset: 20,
    gridTop: 490,
  },
  {
    width: 390,
    height: 844,
    mainTop: 56,
    mainBottom: 834,
    inset: 24,
    gridTop: 432,
  },
])(
  "fits the span pager inside dashboard main at $width × $height",
  ({ width, height, mainTop, mainBottom, inset, gridTop }) => {
    vi.stubGlobal("innerWidth", width);
    vi.stubGlobal("innerHeight", height);
    vi.stubGlobal("matchMedia", (media) => ({
      media,
      matches: media === "(max-width:599.95px)" && width <= 599.95,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));

    // jsdom does not lay out the page. Supply only the geometry the grid measures.
    const main = document.body.appendChild(document.createElement("main"));
    const mainHeight = mainBottom - mainTop;
    main.style.overflowY = "auto";
    main.style.paddingBottom = `${inset}px`;
    Object.defineProperty(main, "clientHeight", { value: mainHeight });
    vi.spyOn(main, "getBoundingClientRect").mockReturnValue(
      new DOMRect(0, mainTop, width, mainHeight),
    );
    const getRect = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function measure() {
        return this.parentElement === main
          ? new DOMRect(0, gridTop, width, 0)
          : getRect.call(this);
      },
    );

    render(<SpanGrid ref={React.createRef()} filters={[]} hideDetailDrawer />, {
      container: main,
    });

    const gridBox = screen.getByTestId("span-grid-rows").parentElement;
    expect(gridBox).toContainElement(
      screen.getByRole("button", { name: "Next page" }),
    );
    const style = getComputedStyle(gridBox);
    expect(style.height).toBe(`${mainBottom - inset - gridTop - 16}px`);
    expect(style.minHeight).toMatch(/^0(?:px)?$/);
  },
);
