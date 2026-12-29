import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import useImagineStore from "src/components/imagine/useImagineStore";

const mocks = vi.hoisted(() => ({
  savedViews: { data: { custom_views: [] } },
  createView: vi.fn(),
  updateView: vi.fn(),
  toolbarProps: vi.fn(),
  sockets: [],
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
  useCreateSavedView: () => ({ mutate: mocks.createView }),
  useUpdateSavedView: () => ({ mutate: mocks.updateView }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: {
        id: "trace-1",
        name: "Checkout flow",
        tags: ["prod", "v2"],
      },
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "bookstore_agent",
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
  const useFalconSocket = (options) => {
    mocks.sockets.push(options);
    return { sendChat: vi.fn(), sendStop: vi.fn() };
  };
  return { useFalconSocket, default: useFalconSocket };
});

vi.mock(
  "src/sections/falcon-ai/hooks/useFalconAPI",
  async (importOriginal) => ({
    ...(await importOriginal()),
    createConversation: async () => ({ result: { id: "conv-1" } }),
  }),
);

vi.mock("src/sections/falcon-ai/components/MessageList", () => ({
  default: () => null,
}));

vi.mock("src/sections/falcon-ai/components/ChatInput", () => ({
  default: ({ onSend }) => (
    <button type="button" onClick={() => onSend("Summarize this trace")}>
      Ask Falcon
    </button>
  ),
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const imagineView = (id, title) => ({
  id,
  name: title,
  tab_type: "imagine",
  config: {
    widgets: [
      { id: `${id}-notes`, type: "markdown", title, config: { content: "" } },
    ],
  },
});

const setViews = (views) => {
  mocks.savedViews = { data: { custom_views: views } };
};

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

const openTab = (id) => act(() => toolbar().onTabChange(id));

describe("TraceDetailDrawerV2 Imagine views", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.toolbarProps.mockClear();
    mocks.createView.mockReset();
    mocks.updateView.mockReset();
    mocks.sockets.length = 0;
    setViews([]);
    useImagineStore.getState().reset();
    vi.spyOn(axios, "post").mockResolvedValue({
      data: { result: { analyses: [] } },
    });
  });

  afterEach(() => {
    // Only the axios spy: restoreAllMocks would also undo setupTests' mocks.
    axios.post.mockRestore?.();
    vi.useRealTimers();
  });

  it("does not write the Trace tab's settings over a just-saved view missing from the cache", async () => {
    mocks.createView.mockImplementation((payload, options) => {
      const created = { id: "view-uncached", name: payload.name, ...payload };
      options?.onSuccess?.({ data: { result: created } });
    });
    renderDrawer();

    act(() => toolbar().onCreateImagineTab());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Ask Falcon" }));
    });
    act(() => {
      mocks.sockets[mocks.sockets.length - 1].onWidgetRender({
        conversation_id: "conv-1",
        action: "add",
        widget: { id: "notes", type: "markdown", title: "Notes" },
      });
    });

    vi.useFakeTimers();
    fireEvent.click(screen.getByRole("button", { name: "Save View" }));
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    expect(toolbar().activeTabId).toBe("view-uncached");

    act(() => {
      vi.advanceTimersByTime(2000);
    });
    expect(mocks.updateView).not.toHaveBeenCalled();
  });

  it("shows the opened saved view's widgets after the Trace tab, not the last view's", () => {
    setViews([
      imagineView("view-a", "View A notes"),
      imagineView("view-b", "View B notes"),
    ]);
    renderDrawer();

    openTab("view-a");
    expect(screen.getByText("View A notes")).toBeInTheDocument();

    openTab("trace");
    openTab("view-b");
    expect(screen.getByText("View B notes")).toBeInTheDocument();
    expect(screen.queryByText("View A notes")).not.toBeInTheDocument();
  });

  it("passes no create handler, so '+' cannot save a list-page view", () => {
    renderDrawer();

    expect(toolbar().onCreateTab).toBeUndefined();
    expect(typeof toolbar().onCreateImagineTab).toBe("function");
    expect(mocks.createView).not.toHaveBeenCalled();
  });

  it("opens the new view after a save from the save prompt, and its analysis runs", async () => {
    mocks.createView.mockImplementation((payload, options) => {
      const created = { id: "view-new", name: payload.name, ...payload };
      setViews([created]);
      options?.onSuccess?.({ data: { result: created } });
    });
    renderDrawer();

    act(() => toolbar().onCreateImagineTab());
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Ask Falcon" }));
    });
    act(() => {
      mocks.sockets[mocks.sockets.length - 1].onWidgetRender({
        conversation_id: "conv-1",
        action: "add",
        widget: {
          id: "summary",
          type: "markdown",
          title: "Summary",
          dynamicAnalysis: { prompt: "Summarize this trace" },
        },
      });
    });
    expect(
      screen.getByText("Save this view to run this analysis"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save View" }));
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));

    expect(toolbar().activeTabId).toBe("view-new");
    expect(
      screen.queryByText("Save this view to run this analysis"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Analyzing this trace...")).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.imagineAnalysis.trigger,
      expect.objectContaining({
        saved_view_id: "view-new",
        trace_id: "trace-1",
        project_id: "project-1",
      }),
    );
  });

  it("resolves trace.* bindings in Imagine widgets from the loaded trace", () => {
    setViews([
      {
        id: "view-trace-info",
        name: "Trace info",
        tab_type: "imagine",
        config: {
          widgets: [
            {
              id: "w1",
              type: "key_value",
              title: "Trace metadata",
              dataBinding: {
                items: [
                  { key: "Trace ID", valuePath: "trace.id" },
                  { key: "Name", valuePath: "trace.name" },
                  { key: "Tags", valuePath: "trace.tags" },
                ],
              },
            },
          ],
        },
      },
    ]);
    renderDrawer();

    openTab("view-trace-info");
    expect(screen.getByText("trace-1")).toBeInTheDocument();
    expect(screen.getByText("Checkout flow")).toBeInTheDocument();
    expect(screen.getByText("prod,v2")).toBeInTheDocument();
    expect(screen.queryByText("—")).not.toBeInTheDocument();
  });
});
