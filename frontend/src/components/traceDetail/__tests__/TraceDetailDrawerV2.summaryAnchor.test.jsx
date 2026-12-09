import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";
import { cssAtWidth, setWindowWidth } from "./phoneWidth.helpers";

const mocks = vi.hoisted(() => ({ getTraceDetail: vi.fn() }));
vi.mock("src/api/project/trace-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
}));
vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({
  default: () => <section aria-label="Selected span details" />,
}));
vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: () => <div>Graph nodes</div>,
}));

const TRACE = {
  trace: { id: "trace-1", tags: [] },
  summary: {
    total_spans: 2,
    total_duration_ms: 1200,
    total_tokens: 240,
    total_cost: 0.5,
  },
  observation_spans: [
    {
      observation_span: {
        id: "root",
        trace: "trace-1",
        name: "Bookstore workflow",
        observation_type: "agent",
        start_time: "2026-10-14T11:08:13Z",
        latency_ms: 1200,
      },
      children: [
        {
          observation_span: {
            id: "child",
            parent_span_id: "root",
            trace: "trace-1",
            name: "Chat completion",
            observation_type: "llm",
            start_time: "2026-10-14T11:08:13Z",
            latency_ms: 1000,
          },
          children: [],
        },
      ],
    },
  ],
};

const STORAGE_KEY = "trace-view-default-project-1";
const matchMedia = window.matchMedia;
const scrollIntoView = Element.prototype.scrollIntoView;

const renderDrawer = (width) => {
  setWindowWidth(width);
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />
    </QueryClientProvider>,
  );
};

const layoutButton = (name) =>
  within(screen.getByRole("group", { name: "Trace layout" })).getByRole(
    "button",
    { name },
  );
const details = () =>
  screen.queryByRole("region", { name: "Selected span details" });

const expectHeaderSummary = (width) => {
  // getByTestId also fails if any layout adds a second summary.
  const strip = screen.getByTestId("trace-summary-line");
  expect(strip).toBeVisible();
  expect(strip.parentElement).toHaveClass("MuiDrawer-paper");
  expect(strip.nextElementSibling).toHaveAttribute("data-drawer-content");
  expect(cssAtWidth(strip, "justify-content", width)).toBe("flex-start");
  expect(cssAtWidth(strip, "padding-left", width)).toBe("0.5rem");
  return strip;
};

describe("TraceDetailDrawerV2 summary strip position", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    localStorage.clear();
    localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify({ showAgentGraph: false }),
    );
    mocks.getTraceDetail.mockReset();
    mocks.getTraceDetail.mockReturnValue({ data: TRACE, isLoading: false });
  });

  afterEach(() => {
    Element.prototype.scrollIntoView = scrollIntoView;
    window.matchMedia = matchMedia;
    localStorage.clear();
  });

  it.each([
    [390, "100vw"],
    [1440, "60vw"],
  ])(
    "keeps one left-aligned header strip in Tree and Timeline at %ipx",
    (width, drawerWidth) => {
      renderDrawer(width);
      expect(layoutButton("Tree")).toHaveAttribute("aria-pressed", "true");
      expect(screen.getByRole("region", { name: "Trace Tree" })).toBeVisible();
      const strip = expectHeaderSummary(width);
      expect(cssAtWidth(strip.parentElement, "width", width)).toBe(drawerWidth);
      expect(strip.firstElementChild).toHaveTextContent(/^Whole trace$/);
      expect(within(strip).getByText("2 spans")).toBeVisible();
      expect(within(strip).getByText("1.2s")).toBeVisible();
      expect(within(strip).getByText("240 tokens")).toBeVisible();
      expect(within(strip).getByText("$0.50", { exact: true })).toBeVisible();

      fireEvent.click(layoutButton("Timeline"));
      expect(screen.getByRole("tree", { name: "Span timeline" })).toBeVisible();
      expect(expectHeaderSummary(width)).toBe(strip);

      fireEvent.click(layoutButton("Tree"));
      expect(expectHeaderSummary(width)).toBe(strip);
    },
  );

  it("shows observed zero without a received-calls note for a parent-only trace", () => {
    mocks.getTraceDetail.mockReturnValue({
      isLoading: false,
      data: {
        ...TRACE,
        capture_coverage: {
          scope: "observed_requests",
          source_summary_present: true,
          request_count: 0,
          coverage_unknown: true,
        },
        summary: {
          ...TRACE.summary,
          total_spans: 1,
          total_tokens: 0,
          total_cost: 0,
        },
        observation_spans: [{ ...TRACE.observation_spans[0], children: [] }],
      },
    });

    renderDrawer(390);
    const strip = expectHeaderSummary(390);
    expect(within(strip).getByText("0 observed tokens")).toBeVisible();
    expect(
      within(strip).getByText("Observed cost: $0.00", { exact: true }),
    ).toBeVisible();
    expect(
      within(strip).queryByTestId("trace-summary-observed-zero"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("note", { name: "Capture coverage" }),
    ).toHaveTextContent("We haven't received any model calls");
  });

  it("stays in place above the agent graph and the selected span on a phone", () => {
    localStorage.setItem(STORAGE_KEY, JSON.stringify({ showAgentGraph: true }));
    renderDrawer(390);
    expect(screen.getByText("Agent Graph")).toBeVisible();
    expect(screen.getByText("Graph nodes")).toBeVisible();
    expect(details()).not.toBeInTheDocument();
    const strip = expectHeaderSummary(390);

    fireEvent.click(screen.getByRole("treeitem", { name: /Chat completion/ }));
    expect(details()).toBeVisible();
    expect(expectHeaderSummary(390)).toBe(strip);

    fireEvent.click(screen.getByRole("button", { name: "Back to spans" }));
    expect(screen.getByText("Agent Graph")).toBeVisible();
    expect(expectHeaderSummary(390)).toBe(strip);
  });
});
