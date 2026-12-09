import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";
import { cssAtWidth, setWindowWidth } from "./phoneWidth.helpers";

const { trace } = vi.hoisted(() => ({
  trace: {
    observation_spans: [
      {
        observation_span: {
          id: "root",
          name: "Workflow",
          observation_type: "agent",
          start_time: "2026-11-27T04:48:39Z",
          latency_ms: 50,
        },
        children: [
          {
            observation_span: {
              id: "child",
              name: "Chat completion",
              observation_type: "llm",
              parent_span_id: "root",
              start_time: "2026-11-27T04:48:39Z",
              latency_ms: 45,
            },
            children: [],
          },
        ],
      },
    ],
  },
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: trace, isLoading: false }),
}));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn().mockResolvedValue({ data: { result: [] } }),
    },
  };
});
vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: () => <div>Graph nodes</div>,
}));
vi.mock("../SpanDetailPane", () => ({
  default: ({ entry }) => (
    <section aria-label="Span details">
      Details: {entry.observation_span.name}
    </section>
  ),
}));

const matchMedia = window.matchMedia;
const scrollIntoView = Element.prototype.scrollIntoView;

const renderDrawer = (width, props) => {
  setWindowWidth(width);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <TraceDetailDrawerV2
        open
        traceId="trace-1"
        projectId="project-1"
        onClose={vi.fn()}
        {...props}
      />
    </QueryClientProvider>,
  );
  return document.querySelector(".MuiDrawer-paper");
};
const childRow = () =>
  screen.getByRole("treeitem", { name: /Chat completion/ });
const backButton = () => screen.getByRole("button", { name: "Back to spans" });
const details = () => screen.getByRole("region", { name: "Span details" });

const resizeHandles = (paper, width) =>
  Array.from(paper.querySelectorAll("div")).filter((el) =>
    ["col-resize", "row-resize"].includes(cssAtWidth(el, "cursor", width)),
  );

describe("trace drawer span navigation", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    localStorage.clear();
  });
  afterEach(() => {
    Element.prototype.scrollIntoView = scrollIntoView;
    window.matchMedia = matchMedia;
  });

  it.each([
    [390, "tap"],
    [360, "Enter"],
  ])(
    "opens on the span list at %i and returns focus after activation with %s",
    (width, activation) => {
      renderDrawer(width);
      const row = childRow();
      expect(
        screen.queryByRole("region", { name: "Span details" }),
      ).not.toBeInTheDocument();

      if (activation === "Enter") {
        row.focus();
        fireEvent.keyDown(row, { key: "Enter" });
      } else {
        fireEvent.click(row);
      }
      expect(details()).toHaveTextContent("Details: Chat completion");
      expect(
        screen.queryByRole("treeitem", { name: /Chat completion/ }),
      ).not.toBeInTheDocument();
      expect(backButton()).toHaveFocus();

      fireEvent.click(backButton());
      expect(
        screen.queryByRole("region", { name: "Span details" }),
      ).not.toBeInTheDocument();
      expect(childRow()).toHaveFocus();
    },
  );

  it.each([360, 390])(
    "insets the trace controls and headings at %i",
    (width) => {
      renderDrawer(width);
      const findButton = () =>
        screen.getByRole("button", { name: "Find in trace" });
      const treeToolbar =
        screen.getByText("Trace Tree").parentElement.parentElement;
      const graphHeading = screen.getByText("Agent Graph");

      expect.soft(cssAtWidth(treeToolbar, "padding-left", width)).toBe("16px");
      expect.soft(cssAtWidth(graphHeading, "padding-left", width)).toBe("16px");
      expect.soft(cssAtWidth(findButton(), "margin-right", width)).toBe("16px");

      fireEvent.click(childRow());
      expect.soft(cssAtWidth(findButton(), "margin-right", width)).toBe("16px");
      fireEvent.click(findButton());
      const findBar = screen.getByRole("search", { name: "Find in trace" });
      expect(cssAtWidth(findBar, "padding-left", width)).toBe("16px");
      expect(cssAtWidth(findBar, "padding-right", width)).toBe("16px");
    },
  );

  it("does not render resize handles on a phone", () => {
    const paper = renderDrawer(390);
    expect(resizeHandles(paper, 390)).toHaveLength(0);
  });

  it.each([false, true])(
    "opens a linked span directly and returns to its row on Back (saved filter: %s)",
    (withFilter) => {
      if (withFilter)
        localStorage.setItem(
          "trace-view-default-project-1",
          JSON.stringify({ spanTypeFilter: ["agent"] }),
        );
      renderDrawer(390, { initialSpanId: "child" });
      expect(details()).toHaveTextContent("Details: Chat completion");
      expect(
        screen.queryByRole("treeitem", { name: /Chat completion/ }),
      ).not.toBeInTheDocument();
      fireEvent.click(backButton());
      expect(childRow()).toHaveFocus();
    },
  );

  it("uses the same one-pane navigation in Timeline on a phone", () => {
    localStorage.setItem(
      "trace-view-default-project-1",
      JSON.stringify({ viewMode: "timeline" }),
    );
    const paper = renderDrawer(390);
    expect(
      screen.queryByRole("region", { name: "Span details" }),
    ).not.toBeInTheDocument();
    expect(resizeHandles(paper, 390)).toHaveLength(0);
    fireEvent.click(childRow());
    expect(details()).toHaveTextContent("Details: Chat completion");
    expect(
      screen.queryByRole("treeitem", { name: /Chat completion/ }),
    ).not.toBeInTheDocument();
    fireEvent.click(backButton());
    expect(childRow()).toHaveFocus();
  });

  it.each([600, 1440])("keeps both resizable panes at %i", (width) => {
    const paper = renderDrawer(width);
    expect(childRow()).toBeVisible();
    expect(details()).toHaveTextContent("Details: Workflow");
    expect(
      within(paper).queryByRole("button", { name: "Back to spans" }),
    ).not.toBeInTheDocument();
    expect(
      cssAtWidth(
        screen.getByRole("tree", { name: "Spans" }).parentElement.parentElement
          .parentElement,
        "width",
        width,
      ),
    ).toBe("40%");
    expect(
      resizeHandles(paper, width).some((el) =>
        el.firstElementChild?.classList.contains("divider-dots"),
      ),
    ).toBe(true);
  });
});
