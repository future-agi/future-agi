/* eslint-disable react/prop-types */
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "src/utils/test-utils";
import ChatDetailDrawerV2 from "../ChatDetailDrawerV2";

const mocks = vi.hoisted(() => ({
  savedViews: [],
  toolbarProps: vi.fn(),
  imagineProps: vi.fn(),
  reorder: vi.fn(),
}));

vi.mock("src/components/traceDetail/DrawerToolbar", () => ({
  default: (props) => {
    mocks.toolbarProps(props);
    return <div data-testid="drawer-toolbar" />;
  },
}));

vi.mock("src/components/imagine/ImagineTab", () => ({
  default: (props) => {
    mocks.imagineProps(props);
    return <div data-testid="imagine-tab" />;
  },
}));

vi.mock("../ChatLeftPanel", () => ({
  default: () => <div data-testid="chat-left-panel" />,
}));

vi.mock("../ChatRightPanel", () => ({
  default: () => <div data-testid="chat-right-panel" />,
}));

vi.mock("../Compare/ChatCompareView", () => ({
  default: () => <div data-testid="chat-compare-view" />,
}));

vi.mock("src/components/share-dialog", () => ({
  ShareDialog: ({ resourceType, resourceId }) => (
    <div
      data-testid="share-dialog"
      data-resource-type={resourceType}
      data-resource-id={resourceId}
    />
  ),
}));

vi.mock("src/api/project/saved-views", () => ({
  useGetWorkspaceSavedViews: () => ({ data: undefined }),
  useRefreshSavedViews: () => vi.fn(),
  classifySavedViewError: () => ({ kind: "unavailable_record" }),
  resolveExpectedRevision: vi.fn(),
  useGetSavedViews: () => ({ data: { custom_views: mocks.savedViews } }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: mocks.reorder }),
}));

vi.mock("src/components/imagine/useImagineStore", () => ({
  default: { getState: () => ({ reset: vi.fn() }) },
}));

const renderWithClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

describe("ChatDetailDrawerV2 share resource", () => {
  it("shares a simulation chat as its call execution", () => {
    renderWithClient(
      <ChatDetailDrawerV2
        data={{
          module: "simulate",
          origin: "simulate",
          id: "call-execution-1",
          simulation_call_type: "text",
        }}
        onClose={vi.fn()}
      />,
    );

    const dialog = screen.getByTestId("share-dialog");
    expect(dialog).toHaveAttribute("data-resource-type", "call_execution");
    expect(dialog).toHaveAttribute("data-resource-id", "call-execution-1");
  });

  it("shares a simulation chat by its call execution even when it has a trace", () => {
    renderWithClient(
      <ChatDetailDrawerV2
        data={{
          module: "simulate",
          id: "call-execution-1",
          trace_id: "trace-1",
        }}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByTestId("share-dialog")).toHaveAttribute(
      "data-resource-type",
      "call_execution",
    );
  });

  it("keeps sharing an observed chat as its trace", () => {
    renderWithClient(
      <ChatDetailDrawerV2
        data={{ module: "project", id: "trace-1", trace_id: "trace-1" }}
        onClose={vi.fn()}
      />,
    );

    const dialog = screen.getByTestId("share-dialog");
    expect(dialog).toHaveAttribute("data-resource-type", "trace");
    expect(dialog).toHaveAttribute("data-resource-id", "trace-1");
  });
});

describe("ChatDetailDrawerV2 Imagine views", () => {
  it("opens the view an Imagine tab just saved", () => {
    mocks.savedViews = [];
    renderWithClient(
      <ChatDetailDrawerV2
        data={{ module: "project", id: "trace-1", project_id: "project-1" }}
        onClose={vi.fn()}
      />,
    );
    act(() => mocks.toolbarProps.mock.lastCall[0].onCreateImagineTab());
    expect(mocks.imagineProps.mock.lastCall[0].savedViewId).toBeNull();

    // The save adds the view to the list before telling the tab
    mocks.savedViews = [
      {
        id: "view-new",
        name: "Latency",
        tab_type: "imagine",
        config: { widgets: [], conversation_id: "conv-1" },
      },
    ];
    act(() => mocks.imagineProps.mock.lastCall[0].onSaved("view-new"));

    expect(mocks.toolbarProps.mock.lastCall[0].activeTabId).toBe("view-new");
    const imagine = mocks.imagineProps.mock.lastCall[0];
    expect(imagine.savedViewId).toBe("view-new");
    expect(imagine.readOnly).toBe(true);
    expect(imagine.savedConversationId).toBe("conv-1");
  });

  it("reorders only the saved views when an unsaved tab is open", () => {
    mocks.savedViews = [
      { id: "errors", name: "Errors", tab_type: "traces", position: 1 },
      { id: "latency", name: "Latency", tab_type: "imagine", position: 2 },
      { id: "slow", name: "Slow traces", tab_type: "traces", position: 3 },
      { id: "topics", name: "Topics", tab_type: "imagine", position: 4 },
    ];
    mocks.reorder.mockClear();
    renderWithClient(
      <ChatDetailDrawerV2
        data={{ module: "project", id: "trace-1", project_id: "project-1" }}
        onClose={vi.fn()}
      />,
    );
    act(() => mocks.toolbarProps.mock.lastCall[0].onCreateImagineTab());

    const { tabs, onReorderTabs } = mocks.toolbarProps.mock.lastCall[0];
    expect(tabs.map((tab) => tab.id)).toEqual([
      "chat",
      "latency",
      "topics",
      "__new_imagine__",
    ]);
    act(() => onReorderTabs(["topics", "__new_imagine__", "latency"]));

    // Only the saved views are sent in the full 0-indexed order; trace views keep theirs.
    expect(mocks.reorder).toHaveBeenCalledWith({
      project_id: "project-1",
      order: [
        { id: "errors", position: 0 },
        { id: "topics", position: 1 },
        { id: "slow", position: 2 },
        { id: "latency", position: 3 },
      ],
    });
  });
});

describe("ChatDetailDrawerV2 saved view tabs", () => {
  // As the list returns them: this person's order, which `position` (the
  // order the views were created in) does not follow.
  const views = [
    { id: "latency", name: "Latency", tab_type: "imagine", position: 4 },
    { id: "slow", name: "Slow traces", tab_type: "traces", position: 2 },
    { id: "topics", name: "Topics", tab_type: "imagine", position: 3 },
    { id: "errors", name: "Errors", tab_type: "traces", position: 1 },
  ];

  const renderToolbar = (savedViews) => {
    mocks.savedViews = savedViews;
    mocks.reorder.mockClear();
    renderWithClient(
      <ChatDetailDrawerV2
        data={{ module: "project", id: "trace-1", project_id: "project-1" }}
        onClose={vi.fn()}
      />,
    );
    return mocks.toolbarProps.mock.lastCall[0];
  };

  it("shows the views in the order the list returns", () => {
    const { tabs } = renderToolbar(views);

    expect(tabs.map((tab) => tab.id)).toEqual(["chat", "latency", "topics"]);
  });

  it("saves the order of every view, leaving the other views in place", () => {
    const { onReorderTabs } = renderToolbar(views);

    // An unsaved Imagine tab can be among the dragged tabs.
    act(() => onReorderTabs(["topics", "__new_imagine__", "latency"]));

    expect(mocks.reorder).toHaveBeenCalledWith({
      project_id: "project-1",
      order: [
        { id: "topics", position: 0 },
        { id: "slow", position: 1 },
        { id: "latency", position: 2 },
        { id: "errors", position: 3 },
      ],
    });
  });

  it("lets a tab be closed only when this person may delete the view", () => {
    const { tabs } = renderToolbar([
      { id: "mine", name: "Mine", tab_type: "imagine", can_delete: true },
      { id: "shared", name: "Shared", tab_type: "imagine", can_delete: false },
    ]);

    const closable = Object.fromEntries(
      tabs.map((tab) => [tab.id, tab.canClose]),
    );
    expect(closable).toMatchObject({ mine: true, shared: false });
  });
});
