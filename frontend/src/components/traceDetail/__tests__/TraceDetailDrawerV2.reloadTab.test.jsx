import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  getTraceDetail: vi.fn(),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.getTraceDetail(...args),
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi
        .fn()
        .mockResolvedValue({ data: { status: true, result: { counts: {} } } }),
    },
  };
});

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: () => null,
}));

vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const TRACE_LOADED = {
  isLoading: false,
  data: {
    trace: { id: "trace-1", tags: [] },
    observation_spans: [
      {
        observation_span: {
          id: "span-root",
          trace: "trace-1",
          name: "traced_run",
          observation_type: "chain",
          start_time: "2026-10-14T11:08:13Z",
          latency_ms: 80,
        },
        eval_scores: [],
        children: [
          {
            observation_span: {
              id: "span-child",
              trace: "trace-1",
              parent_span_id: "span-root",
              name: "answer_question",
              observation_type: "llm",
              start_time: "2026-10-14T11:08:14Z",
              latency_ms: 55,
            },
            eval_scores: [
              {
                id: "eval-1",
                eval_config_id: "cfg-is-json",
                eval_name: "is_json",
                output_type: "Pass/Fail",
                result: true,
                score: 100,
                status: "completed",
              },
            ],
            children: [],
          },
        ],
      },
    ],
  },
};

function readHostDrawerParam() {
  const raw = new URLSearchParams(window.location.search).get(
    "traceDetailDrawerOpen",
  );
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

// Mirrors LLMTracing/states.js: writes traceDetailDrawerOpen directly via
// window.history.replaceState (bypassing react-router) and reads it back on
// reload from window.location.search.
function ObserveHostHarness() {
  const [drawerState, setDrawerState] = useState(() => readHostDrawerParam());

  const openTrace = () => {
    const next = { traceId: "trace-1", projectId: "project-1" };
    const url = new URL(window.location.href);
    url.searchParams.set("traceDetailDrawerOpen", JSON.stringify(next));
    window.history.replaceState(window.history.state, "", url.toString());
    setDrawerState(next);
  };

  const closeTrace = () => {
    const url = new URL(window.location.href);
    url.searchParams.delete("traceDetailDrawerOpen");
    window.history.replaceState(window.history.state, "", url.toString());
    setDrawerState(null);
  };

  return (
    <>
      <button type="button" onClick={openTrace}>
        Open trace
      </button>
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId={drawerState?.traceId || null}
        open={Boolean(drawerState)}
        onClose={closeTrace}
        projectId="project-1"
      />
    </>
  );
}

// Mirrors TraceFullPage.jsx: passes searchParams.get("span_id") as
// initialSpanId so clearing span_id transitions initialSpanId to null.
function FullPageHostHarness() {
  const [searchParams] = useSearchParams();
  return (
    <TraceDetailDrawerV2
      persistSelectionInUrl
      open
      traceId="trace-1"
      projectId="project-1"
      onClose={vi.fn()}
      initialFullscreen
      initialSpanId={searchParams.get("span_id")}
    />
  );
}

const renderWithClient = (element, route) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrap = (node) => (
    <QueryClientProvider client={client}>{node}</QueryClientProvider>
  );
  const view = renderWithRouter(wrap(element), { route });
  return {
    ...view,
    rerenderNode: (nextNode) => view.rerender(wrap(nextNode)),
  };
};

describe("TraceDetailDrawerV2 span and tab reload persistence", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    localStorage.clear();
    window.history.replaceState({}, "", "/");
    mocks.getTraceDetail.mockReset();
    mocks.getTraceDetail.mockReturnValue(TRACE_LOADED);
  });

  afterEach(() => {
    cleanup();
    window.history.replaceState({}, "", "/");
  });

  it("preserves host history.replaceState keys (traceDetailDrawerOpen) and reopens the span Evals tab on reload", () => {
    const { unmount } = renderWithClient(
      <ObserveHostHarness />,
      "/dashboard/observe/project-1?tab=traces",
    );

    // Host opens the drawer via window.history.replaceState (invisible to router).
    fireEvent.click(screen.getByRole("button", { name: "Open trace" }));
    fireEvent.click(screen.getByRole("treeitem", { name: /answer_question/ }));
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));

    const params = new URLSearchParams(window.location.search);
    expect(params.get("tab")).toBe("traces");
    expect(JSON.parse(params.get("traceDetailDrawerOpen"))).toEqual({
      traceId: "trace-1",
      projectId: "project-1",
    });
    expect(params.get("span_id")).toBe("span-child");
    expect(params.get("span_tab")).toBe("evals");

    // Capture the URL as a browser reload sees it before React unmounts.
    const reloadedUrl = `${window.location.pathname}${window.location.search}`;
    unmount();

    // Reload from that URL: host reopens the drawer on span-child's Evals tab.
    renderWithClient(<ObserveHostHarness />, reloadedUrl);

    expect(
      screen.queryByText("Select a span to view details"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("span-child")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByText("is_json")).toBeVisible();
  });

  it("clears span_id and span_tab when closed externally or unmounted while keeping host params", () => {
    const { rerenderNode, unmount } = renderWithClient(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />,
      "/dashboard/observe/project-1?tab=traces",
    );

    fireEvent.click(screen.getByRole("treeitem", { name: /answer_question/ }));
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(new URLSearchParams(window.location.search).get("span_id")).toBe(
      "span-child",
    );
    expect(new URLSearchParams(window.location.search).get("span_tab")).toBe(
      "evals",
    );

    // Host closes the drawer directly without clicking the drawer close button.
    rerenderNode(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open={false}
        onClose={vi.fn()}
        projectId="project-1"
      />,
    );

    let params = new URLSearchParams(window.location.search);
    expect(params.get("span_id")).toBeNull();
    expect(params.get("span_tab")).toBeNull();
    expect(params.get("tab")).toBe("traces");

    // Reopen, pick the Evals tab again, then unmount while open.
    rerenderNode(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />,
    );
    fireEvent.click(screen.getByRole("treeitem", { name: /answer_question/ }));
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(new URLSearchParams(window.location.search).get("span_tab")).toBe(
      "evals",
    );

    unmount();
    params = new URLSearchParams(window.location.search);
    expect(params.get("span_id")).toBeNull();
    expect(params.get("span_tab")).toBeNull();
    expect(params.get("tab")).toBe("traces");
  });

  it("does not snap back to the root span when span_id is cleared on TraceFullPage", () => {
    renderWithClient(
      <FullPageHostHarness />,
      "/dashboard/observe/project-1/trace/trace-1?span_id=span-child&span_tab=evals",
    );

    expect(screen.getByText("span-child")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    // Deselecting the active span clears span_id, making initialSpanId null.
    fireEvent.click(screen.getByRole("treeitem", { name: /answer_question/ }));

    expect(screen.getByText("Select a span to view details")).toBeVisible();
    expect(screen.queryByText("span-root")).not.toBeInTheDocument();
    const params = new URLSearchParams(window.location.search);
    expect(params.get("span_id")).toBeNull();
    expect(params.get("span_tab")).toBeNull();
  });

  it("resets the tab to Preview when navigating to another span via View span or tree click", () => {
    renderWithClient(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />,
      "/dashboard/observe/project-1/trace/trace-1?span_id=span-root&span_tab=evals",
    );

    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    // View span from an Evals row calls handleViewSpan -> must reset to Preview.
    fireEvent.click(screen.getByRole("button", { name: "View span" }));

    expect(screen.getByText("span-child")).toBeVisible();
    expect(screen.getByRole("tab", { name: "Preview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(new URLSearchParams(window.location.search).get("span_id")).toBe(
      "span-child",
    );
    expect(
      new URLSearchParams(window.location.search).get("span_tab"),
    ).toBeNull();

    // Switching to Evals and clicking another span in the tree also resets.
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    fireEvent.click(screen.getByRole("treeitem", { name: /traced_run/ }));

    expect(screen.getByRole("tab", { name: "Preview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(
      new URLSearchParams(window.location.search).get("span_tab"),
    ).toBeNull();
  });

  it("honours host evalFocus on reload without adding a competing span_tab and ignores host tab", () => {
    const { unmount } = renderWithClient(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        initialEvalFocus
      />,
      "/dashboard/observe/project-1?tab=evals&evalFocus=true&span_id=span-child",
    );

    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    fireEvent.click(screen.getByRole("tab", { name: "Preview" }));
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));

    const params = new URLSearchParams(window.location.search);
    expect(params.get("span_tab")).toBeNull();
    expect(params.get("tab")).toBe("evals");
    unmount();

    // Without evalFocus or span_tab, a host tab=evals must not be read or removed.
    renderWithClient(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />,
      "/dashboard/observe/project-1?tab=evals&span_id=span-child",
    );
    expect(screen.getByRole("tab", { name: "Preview" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(new URLSearchParams(window.location.search).get("tab")).toBe(
      "evals",
    );
  });

  it("writes no span keys to the URL for a host that does not opt in", () => {
    renderWithClient(
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />,
      "/dashboard/develop/dataset-1?tab=data",
    );

    fireEvent.click(screen.getByRole("treeitem", { name: /answer_question/ }));
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));

    const params = new URLSearchParams(window.location.search);
    expect(params.get("span_id")).toBeNull();
    expect(params.get("span_tab")).toBeNull();
    expect(params.get("tab")).toBe("data");
  });

  it("opens a span the host selects on Preview, not on the tab left from the previous span", () => {
    const { rerenderNode } = renderWithClient(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        initialSpanId="span-root"
      />,
      "/dashboard/observe/project-1?tab=spans",
    );

    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "true",
    );

    // The host's grid selects another span of the same trace.
    rerenderNode(
      <TraceDetailDrawerV2
        persistSelectionInUrl
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
        initialSpanId="span-child"
      />,
    );

    expect(screen.getByRole("tab", { name: "Evals" })).toHaveAttribute(
      "aria-selected",
      "false",
    );
    const params = new URLSearchParams(window.location.search);
    expect(params.get("span_id")).toBe("span-child");
    expect(params.get("span_tab")).toBeNull();
  });
});
