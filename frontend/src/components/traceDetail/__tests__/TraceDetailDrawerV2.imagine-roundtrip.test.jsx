import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import useImagineStore from "src/components/imagine/useImagineStore";

const mocks = vi.hoisted(() => ({
  savedViews: { data: { custom_views: [] } },
  toolbarProps: vi.fn(),
  displayProps: vi.fn(),
  filterProps: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => mocks.savedViews,
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (props) => {
    mocks.displayProps(props);
    return null;
  },
}));

vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: (props) => {
    mocks.filterProps(props);
    return null;
  },
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", tags: [] },
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "root_agent",
            observation_type: "agent",
            start_time: "2026-10-14T11:08:13Z",
          },
          children: [],
        },
      ],
    },
  }),
}));

vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false, data: undefined }),
}));

vi.mock("../DrawerToolbar", () => ({
  default: (props) => {
    mocks.toolbarProps(props);
    return null;
  },
}));

vi.mock("../DrawerHeader", () => ({ default: () => null }));
vi.mock("../SpanDetailPane", () => ({ default: () => null }));
vi.mock("src/sections/falcon-ai/hooks/useFalconSocket", () => {
  const useFalconSocket = () => ({ sendChat: vi.fn(), sendStop: vi.fn() });
  return { useFalconSocket, default: useFalconSocket };
});
vi.mock("src/sections/falcon-ai/components/MessageList", () => ({
  default: () => null,
}));
vi.mock("src/sections/falcon-ai/components/ChatInput", () => ({
  default: () => null,
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const STORAGE_KEY = "trace-view-default-project-1";

const renderDrawer = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />
    </QueryClientProvider>,
  );

const toolbar = () => mocks.toolbarProps.mock.lastCall[0];
const display = () => mocks.displayProps.mock.lastCall[0];
const filterPanel = () => mocks.filterProps.mock.lastCall[0];

describe("TraceDetailDrawerV2 Imagine round-trip state preservation", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    localStorage.removeItem(STORAGE_KEY);
    mocks.toolbarProps.mockClear();
    mocks.displayProps.mockClear();
    mocks.filterProps.mockClear();
    mocks.savedViews = { data: { custom_views: [] } };
    useImagineStore.getState().reset();
    vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { analyses: [] } },
    });
  });

  afterEach(() => {
    axios.post.mockRestore?.();
    localStorage.removeItem(STORAGE_KEY);
  });

  it("preserves session display settings, filters, and localStorage default across Imagine -> Trace", () => {
    renderDrawer();

    const appliedFilters = [
      { field: "observation_type", operator: "equals", value: "llm" },
    ];

    act(() => {
      display().onViewModeChange("timeline");
      display().onSpanTypeFilterChange("llm");
      display().onToggleMetric("latency");
      display().onToggleAgentGraph();
      filterPanel().onApply(appliedFilters);
    });

    const savedBeforeImagine = JSON.parse(localStorage.getItem(STORAGE_KEY));
    expect(savedBeforeImagine).toEqual(
      expect.objectContaining({
        viewMode: "timeline",
        spanTypeFilter: "llm",
        showAgentGraph: false,
        filters: appliedFilters,
      }),
    );
    expect(savedBeforeImagine.visibleMetrics.latency).toBe(false);

    // Open Imagine tab and then return to the Trace tab.
    act(() => toolbar().onCreateImagineTab());
    expect(toolbar().activeTabId).not.toBe("trace");

    act(() => toolbar().onTabChange("trace"));
    expect(toolbar().activeTabId).toBe("trace");

    // Display settings, span filters, and saved localStorage default must all survive.
    expect(display().viewMode).toBe("timeline");
    expect(display().spanTypeFilter).toBe("llm");
    expect(display().visibleMetrics.latency).toBe(false);
    expect(display().showAgentGraph).toBe(false);
    expect(filterPanel().currentFilters).toEqual(appliedFilters);
    expect(toolbar().hasActiveFilter).toBe(true);

    const savedAfterReturn = JSON.parse(localStorage.getItem(STORAGE_KEY));
    expect(savedAfterReturn).toEqual(savedBeforeImagine);
  });

  it("falls back to in-memory Trace state across Imagine -> Trace when localStorage throws", () => {
    const getSpy = vi
      .spyOn(Storage.prototype, "getItem")
      .mockImplementation(() => {
        throw new Error("storage disabled");
      });
    const setSpy = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("storage disabled");
      });

    try {
      renderDrawer();

      const appliedFilters = [
        { field: "name", operator: "contains", value: "llm" },
      ];
      act(() => {
        display().onViewModeChange("timeline");
        display().onSpanTypeFilterChange("tool");
        filterPanel().onApply(appliedFilters);
      });

      act(() => toolbar().onCreateImagineTab());
      act(() => toolbar().onTabChange("trace"));

      expect(display().viewMode).toBe("timeline");
      expect(display().spanTypeFilter).toBe("tool");
      expect(filterPanel().currentFilters).toEqual(appliedFilters);
    } finally {
      getSpy.mockRestore();
      setSpy.mockRestore();
    }
  });
});
