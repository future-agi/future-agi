import { describe, it, expect, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { PREVIEW_CHARS } from "src/sections/common/Values/CodeBlock";
import SpanDetailPane from "../SpanDetailPane";

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));

vi.mock("src/components/ScoresListSection/ScoresListSection", () => ({
  default: ({ renderActions }) => (
    <div data-testid="scores-list">{renderActions}</div>
  ),
}));

vi.mock("../EvalsTabView", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <div data-testid="evals-tab" />,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const makeEntry = (index, overrides = {}) => ({
  observation_span: {
    id: `span-${index}`,
    trace: "trace-1",
    name: `llm call ${index}`,
    observation_type: "llm",
    start_time: new Date(Date.UTC(2026, 11, 1, 10, 0, index)).toISOString(),
    latency_ms: 100,
    tags: [],
    input: `input ${index}`,
    output: `output ${index}`,
    ...overrides,
  },
  children: [],
});

const renderPane = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane projectId="project-1" onClose={() => {}} {...props} />
    </QueryClientProvider>,
  );

const scrollRowsTo = (el, value) => {
  Object.defineProperty(el, "scrollTop", {
    configurable: true,
    writable: true,
    value,
  });
  fireEvent.scroll(el);
};

const parseTranslateY = (el) => {
  const match = /translateY\((-?\d+(?:\.\d+)?)px\)/.exec(
    el.style.transform || "",
  );
  return match ? Number(match[1]) : NaN;
};

describe("SpanDetailPane Log View virtualization and payload guard", () => {
  it("virtualizes 1,000 expanded rows, scrolls to row 900, and resets height on Collapse all", async () => {
    const user = userEvent.setup();
    const largeChunk = `# heading\n${"a".repeat(20000)}`;
    const entries = Array.from({ length: 1000 }, (_, i) =>
      makeEntry(i, { input: largeChunk, output: largeChunk }),
    );

    renderPane({ entry: entries[0], allSpans: entries });

    await user.click(screen.getByText("Log View"));
    await user.click(screen.getByRole("button", { name: "Expand all" }));

    const rowsEl = screen.getByTestId("log-view-rows");
    const mounted = rowsEl.querySelectorAll("[data-index]");
    expect(mounted.length).toBeGreaterThan(0);
    expect(mounted.length).toBeLessThan(20);
    expect(
      screen.getByRole("button", { name: "Collapse all" }),
    ).toBeInTheDocument();

    scrollRowsTo(rowsEl, 900 * 420);
    await waitFor(() => {
      const row900 = rowsEl.querySelector('[data-index="900"]');
      expect(row900).not.toBeNull();
      expect(within(row900).getByText("Input")).toBeInTheDocument();
      expect(rowsEl.querySelector('[data-index="0"]')).toBeNull();
    });

    await user.click(screen.getByRole("button", { name: "Collapse all" }));
    await waitFor(() => {
      const inner = screen.getByTestId("log-view-rows-inner");
      expect(inner.style.height).toBe(`${1000 * 32}px`);
    });
  });

  it("keeps other rows still on single-row toggle and re-measures after bulk mode switches", async () => {
    const user = userEvent.setup();
    const rectSpy = vi
      .spyOn(Element.prototype, "getBoundingClientRect")
      .mockImplementation(function mockRect() {
        if (this.hasAttribute?.("data-index")) {
          return {
            width: 600,
            height: 100,
            top: 0,
            left: 0,
            bottom: 100,
            right: 600,
            x: 0,
            y: 0,
            toJSON: () => {},
          };
        }
        if (this.getAttribute?.("data-testid") === "log-view-rows") {
          return {
            width: 600,
            height: 600,
            top: 0,
            left: 0,
            bottom: 600,
            right: 600,
            x: 0,
            y: 0,
            toJSON: () => {},
          };
        }
        return {
          width: 0,
          height: 0,
          top: 0,
          left: 0,
          bottom: 0,
          right: 0,
          x: 0,
          y: 0,
          toJSON: () => {},
        };
      });

    try {
      const entries = Array.from({ length: 50 }, (_, i) => makeEntry(i));
      renderPane({ entry: entries[0], allSpans: entries });

      await user.click(screen.getByText("Log View"));
      const rowsEl = screen.getByTestId("log-view-rows");

      scrollRowsTo(rowsEl, 20 * 100);
      await waitFor(() => {
        expect(rowsEl.querySelector('[data-index="22"]')).not.toBeNull();
      });
      // Wait past virtualizer's isScrollingResetDelay (150ms)
      await new Promise((resolve) => setTimeout(resolve, 220));

      const beforeOffsets = new Map();
      rowsEl.querySelectorAll("[data-index]").forEach((el) => {
        beforeOffsets.set(el.getAttribute("data-index"), parseTranslateY(el));
      });

      const targetRow = rowsEl.querySelector('[data-index="22"]');
      await user.click(within(targetRow).getByText("llm call 22"));

      rowsEl.querySelectorAll("[data-index]").forEach((el) => {
        const idx = el.getAttribute("data-index");
        if (idx !== "22" && beforeOffsets.has(idx)) {
          expect(parseTranslateY(el)).toBe(beforeOffsets.get(idx));
        }
      });

      // Immediate bulk action path (scroll settled): rows stay spaced 100px apart
      await user.click(screen.getByText("JSON"));
      await waitFor(() => {
        const mounted = Array.from(rowsEl.querySelectorAll("[data-index]"));
        expect(mounted.length).toBeGreaterThan(2);
        for (let i = 1; i < mounted.length; i += 1) {
          expect(
            parseTranslateY(mounted[i]) - parseTranslateY(mounted[i - 1]),
          ).toBe(100);
        }
      });

      // Bulk action during active scroll: deferred re-measure runs at scroll end
      scrollRowsTo(rowsEl, 21 * 100);
      await user.click(screen.getByText("Markdown"));
      await waitFor(
        () => {
          const mounted = Array.from(rowsEl.querySelectorAll("[data-index]"));
          expect(mounted.length).toBeGreaterThan(2);
          for (let i = 1; i < mounted.length; i += 1) {
            expect(
              parseTranslateY(mounted[i]) - parseTranslateY(mounted[i - 1]),
            ).toBe(100);
          }
        },
        { timeout: 1000 },
      );
    } finally {
      rectSpy.mockRestore();
    }
  });

  it("preserves row expansion across scroll remount while resetting per-card view mode", async () => {
    const user = userEvent.setup();
    const entries = Array.from({ length: 100 }, (_, i) =>
      makeEntry(i, { input: JSON.stringify({ step: i }) }),
    );
    renderPane({ entry: entries[0], allSpans: entries });

    await user.click(screen.getByText("Log View"));
    const rowsEl = screen.getByTestId("log-view-rows");

    const row0 = rowsEl.querySelector('[data-index="0"]');
    await user.click(within(row0).getByText("llm call 0"));
    expect(within(row0).getByText("Input")).toBeInTheDocument();
    expect(row0.querySelector("code.language-json")).toBeNull();

    // Switch only the first card to Raw
    const rawButtons = within(row0).getAllByText("Raw");
    await user.click(rawButtons[0]);
    expect(row0.querySelector("code.language-json")).not.toBeNull();

    // Scroll row 0 out of range, then back
    scrollRowsTo(rowsEl, 80 * 32);
    await waitFor(() => {
      expect(rowsEl.querySelector('[data-index="0"]')).toBeNull();
    });

    scrollRowsTo(rowsEl, 0);
    await waitFor(() => {
      const remounted = rowsEl.querySelector('[data-index="0"]');
      expect(remounted).not.toBeNull();
      expect(within(remounted).getByText("Input")).toBeInTheDocument();
      expect(remounted.querySelector("code.language-json")).toBeNull();
    });
  });

  it("size-guards large JSON payloads in Log View, copies full text, and remembers Show all across scroll", async () => {
    const user = userEvent.setup();
    const bigInput = { payload: "x".repeat(210000) };
    const fullPretty = JSON.stringify(bigInput, null, 2);
    const entries = [
      makeEntry(0, { input: bigInput, output: null }),
      ...Array.from({ length: 99 }, (_, i) => makeEntry(i + 1)),
    ];

    renderPane({ entry: entries[0], allSpans: entries });
    await user.click(screen.getByText("Log View"));
    const rowsEl = screen.getByTestId("log-view-rows");

    const row0 = rowsEl.querySelector('[data-index="0"]');
    await user.click(within(row0).getByText("llm call 0"));
    await user.click(screen.getByText("JSON"));

    expect(row0.querySelector("code.language-json")).toBeNull();
    const showAllBtn = within(row0).getByRole("button", {
      name: new RegExp(
        `Show all \\(${fullPretty.length.toLocaleString("en-US")} chars\\)`,
      ),
    });
    expect(showAllBtn).toBeInTheDocument();
    expect(row0.textContent.length).toBeLessThan(PREVIEW_CHARS + 500);

    const writeText = vi.spyOn(navigator.clipboard, "writeText");
    const copyIcon = row0.querySelector('[data-icon="solar:copy-linear"]');
    await user.click(copyIcon.closest("button"));
    expect(writeText).toHaveBeenCalledWith(fullPretty);

    await user.click(showAllBtn);
    expect(
      within(row0).queryByRole("button", { name: /Show all/ }),
    ).toBeNull();
    expect(row0.querySelector("code.language-json")).toBeNull();
    expect(row0.textContent.length).toBeGreaterThan(200000);

    // Scroll out and back — Show all choice persists
    scrollRowsTo(rowsEl, 80 * 32);
    await waitFor(() => {
      expect(rowsEl.querySelector('[data-index="0"]')).toBeNull();
    });

    scrollRowsTo(rowsEl, 0);
    await waitFor(() => {
      const remounted = rowsEl.querySelector('[data-index="0"]');
      expect(remounted).not.toBeNull();
      expect(
        within(remounted).queryByRole("button", { name: /Show all/ }),
      ).toBeNull();
      expect(remounted.textContent.length).toBeGreaterThan(200000);
    });
  });

  it("leaves the Preview tab unguarded so find-in-page matches past PREVIEW_CHARS", async () => {
    const prevCSS = globalThis.CSS;
    const prevHighlight = window.Highlight;
    globalThis.CSS = { ...(prevCSS || {}), highlights: new Map() };
    window.Highlight = Set;
    try {
      const user = userEvent.setup();
      const marker = "TAIL_MARKER_AFTER_20K";
      const bigEntry = makeEntry(0, {
        input: `${"a".repeat(PREVIEW_CHARS + 5000)} ${marker}`,
        output: "ok",
      });

      const { unmount } = renderPane({ entry: bigEntry, allSpans: [bigEntry] });

      expect(screen.queryByRole("button", { name: /Show all/i })).toBeNull();
      const searchInput = screen.getByPlaceholderText("Search");
      await user.type(searchInput, marker);

      await waitFor(() => {
        expect(screen.getByText("1 of 1")).toBeInTheDocument();
      });
      unmount();
    } finally {
      if (prevCSS === undefined) delete globalThis.CSS;
      else globalThis.CSS = prevCSS;
      if (prevHighlight === undefined) delete window.Highlight;
      else window.Highlight = prevHighlight;
    }
  });
});
