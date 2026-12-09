import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { setWindowWidth } from "./phoneWidth.helpers";

const mocks = vi.hoisted(() => ({ getTraceDetail: vi.fn() }));
vi.mock("src/api/project/saved-views", async (original) => ({
  ...(await original()),
  useGetSavedViews: () => ({ data: undefined }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));
vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../TraceDisplayPanel", async (original) => ({
  ...(await original()),
  default: () => null,
}));
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const entry = (id, fields = {}, children = []) => ({
  observation_span: {
    id,
    trace: "trace-1",
    name: id,
    observation_type: "tool",
    ...fields,
  },
  children,
});
const loadedTrace = () => ({
  isLoading: false,
  isError: false,
  data: {
    trace: { id: "trace-1", tags: [] },
    observation_spans: [
      entry("root", {}, [
        entry("initial", { parent_span_id: "root" }),
        entry("child", { parent_span_id: "root", output: "needle" }),
      ]),
    ],
  },
});
function mount(initialSpanId) {
  const client = new QueryClient();
  const ui = () => (
    <QueryClientProvider client={client}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={() => {}}
        projectId="project-1"
        initialSpanId={initialSpanId}
      />
    </QueryClientProvider>
  );
  const view = render(ui());
  return {
    drawer: document.querySelector(".MuiDrawer-paper"),
    refresh: () => view.rerender(ui()),
  };
}
function search() {
  fireEvent.click(screen.getByRole("button", { name: "Find in trace" }));
  const input = screen.getByRole("textbox", { name: "Find in trace" });
  fireEvent.change(input, { target: { value: "needle" } });
  return input;
}
const activeRanges = () => [
  ...(CSS.highlights.get("trace-search-active") || []),
];

// Flush actual highlight/observer animation frames without relying on elapsed
// wall time. This also ensures the first reveal is finished before scroll-away.
async function settleFrames() {
  await act(async () => {
    await new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    );
  });
}

beforeEach(() => {
  setWindowWidth(1440);
  localStorage.clear();
  localStorage.setItem(
    "trace-view-default-project-1",
    JSON.stringify({ showAgentGraph: false, filters: [] }),
  );
  mocks.getTraceDetail.mockReturnValue(loadedTrace());
  Element.prototype.scrollIntoView = vi.fn();
  vi.stubGlobal("CSS", { ...globalThis.CSS, highlights: new Map() });
  vi.stubGlobal("Highlight", class Highlight extends Set {});
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("loaded trace find asynchronous selection", () => {
  it.each([
    ["root", undefined, false],
    ["initial span", "initial", false],
    ["root after error/retry", undefined, true],
    ["initial span after error/retry", "initial", true],
  ])(
    "selects a child match instead of %s when loading finishes",
    async (_, initialSpanId, retry) => {
      const refetch = vi.fn();
      mocks.getTraceDetail.mockReturnValue({ isLoading: true, refetch });
      const { drawer, refresh } = mount(initialSpanId);
      const input = search();
      expect(screen.getByText("0 of 0")).toBeInTheDocument();

      if (retry) {
        mocks.getTraceDetail.mockReturnValue({
          isLoading: false,
          isError: true,
          error: { statusCode: 503 },
          refetch,
        });
        refresh();
        fireEvent.click(screen.getByRole("button", { name: "Retry" }));
        expect(refetch).toHaveBeenCalledOnce();
        mocks.getTraceDetail.mockReturnValue({ isLoading: true, refetch });
        refresh();
      }

      mocks.getTraceDetail.mockReturnValue(loadedTrace());
      refresh();
      expect(input).toHaveValue("needle");
      expect(screen.getByText("1 of 1")).toBeInTheDocument();
      await waitFor(() =>
        expect(
          drawer.querySelector('[role="treeitem"][aria-selected="true"]'),
        ).toHaveTextContent("child"),
      );
      expect(screen.getByTestId("trace-find-field")).toHaveTextContent(
        "needle",
      );
      expect(activeRanges().map((range) => range.toString())).toContain(
        "needle",
      );
    },
  );
});

describe("loaded trace find repeated single-match navigation", () => {
  it.each(["Next match", "Previous match", "Enter", "Shift+Enter"])(
    "%s scrolls the same occurrence back into view after scroll-away",
    async (navigation) => {
      mount();
      const input = search();
      const field = await screen.findByTestId("trace-find-field");
      await settleFrames();
      expect(screen.getByText("1 of 1")).toBeInTheDocument();
      const ranges = activeRanges().filter((range) =>
        field.contains(range.startContainer),
      );
      expect(ranges).toHaveLength(1);

      // jsdom has no layout. Model a 100px viewport and a match at y=500;
      // the real highlight hook must center that range via scrollTop.
      Object.defineProperties(field, {
        scrollHeight: { configurable: true, value: 1000 },
        clientHeight: { configurable: true, value: 100 },
      });
      vi.spyOn(field, "getBoundingClientRect").mockReturnValue({
        top: 0,
        bottom: 100,
      });
      const rangePrototype = Object.getPrototypeOf(ranges[0]);
      const originalRect = Object.getOwnPropertyDescriptor(
        rangePrototype,
        "getBoundingClientRect",
      );
      Object.defineProperty(rangePrototype, "getBoundingClientRect", {
        configurable: true,
        value() {
          return {
            top: 500 - field.scrollTop,
            bottom: 520 - field.scrollTop,
            width: 60,
            height: 20,
          };
        },
      });
      try {
        // Start with the match centered, then simulate scrolling it away.
        field.scrollTop = 460;
        field.scrollTop = 0;
        fireEvent.scroll(field);
        if (navigation.endsWith("Enter")) {
          fireEvent.keyDown(input, {
            key: "Enter",
            shiftKey: navigation === "Shift+Enter",
          });
        } else {
          fireEvent.click(screen.getByRole("button", { name: navigation }));
        }
        await settleFrames();
        expect(screen.getByText("1 of 1")).toBeInTheDocument();
        expect(screen.getByTestId("trace-find-field")).toBe(field);
        expect(field.scrollTop).toBe(460);
        expect(
          activeRanges().filter((range) =>
            field.contains(range.startContainer),
          ),
        ).toHaveLength(1);
      } finally {
        if (originalRect)
          Object.defineProperty(
            rangePrototype,
            "getBoundingClientRect",
            originalRect,
          );
        else delete rangePrototype.getBoundingClientRect;
      }
    },
  );
});
