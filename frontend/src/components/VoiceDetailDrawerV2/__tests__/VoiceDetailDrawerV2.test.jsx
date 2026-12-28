/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, userEvent } from "src/utils/test-utils";
import VoiceDetailDrawerV2 from "../VoiceDetailDrawerV2";

const mocks = vi.hoisted(() => ({
  canEdit: true,
  savedViews: [],
  toolbarProps: vi.fn(),
  imagineProps: vi.fn(),
  rightPanelProps: vi.fn(),
  addTagsPopoverProps: vi.fn(),
  useGetTraceDetail: vi.fn(() => ({
    data: undefined,
    isLoading: false,
    isSuccess: false,
    isPlaceholderData: false,
  })),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: mocks.canEdit, canDelete: false }),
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

vi.mock("../VoiceLeftPanel", () => ({
  default: () => <div data-testid="voice-left-panel" />,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: (...args) => mocks.useGetTraceDetail(...args),
}));

vi.mock("src/components/traceDetail/AddTagsPopover", () => ({
  default: (props) => {
    mocks.addTagsPopoverProps(props);
    return (
      <div
        data-testid="add-tags-popover"
        data-open={String(props.open)}
        data-trace-id={props.traceId}
      />
    );
  },
}));

vi.mock("../VoiceRightPanel", () => ({
  default: (props) => {
    mocks.rightPanelProps(props);
    return (
      <>
        <button type="button" onClick={() => props.onAction("queue")}>
          Open queue action
        </button>
        <button type="button" onClick={() => props.onAction("tags")}>
          Open tags action
        </button>
      </>
    );
  },
}));

vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: ({ anchorEl, sourceType, sourceIds }) => (
      <div
        data-testid="add-to-queue-dialog"
        data-open={String(Boolean(anchorEl))}
        data-source-type={sourceType}
        data-source-ids={sourceIds.join(",")}
      />
    ),
  }),
);

vi.mock("src/components/share-dialog", () => ({
  ShareDialog: ({ open, resourceType, resourceId, fallbackShareUrl }) => (
    <div
      data-testid="share-dialog"
      data-open={String(open)}
      data-resource-type={resourceType}
      data-resource-id={resourceId}
      data-fallback-url={fallbackShareUrl || ""}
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
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
}));

vi.mock("src/components/imagine/useImagineStore", () => ({
  default: {
    getState: () => ({ reset: vi.fn() }),
  },
}));

const renderWithClient = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
};

describe("VoiceDetailDrawerV2 queue source", () => {
  it("adds observed voice calls to queues as traces instead of spans", async () => {
    const user = userEvent.setup();

    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "project",
          id: "call-execution-1",
          trace_id: "trace-1",
          status: "completed",
        }}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Open queue action" }));

    expect(screen.getByTestId("add-to-queue-dialog")).toHaveAttribute(
      "data-source-type",
      "trace",
    );
    expect(screen.getByTestId("add-to-queue-dialog")).toHaveAttribute(
      "data-source-ids",
      "trace-1",
    );
  });

  it("falls back to call_execution only when a voice call has no trace", async () => {
    const user = userEvent.setup();

    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "simulate",
          id: "call-execution-1",
          status: "completed",
        }}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Open queue action" }));

    expect(screen.getByTestId("add-to-queue-dialog")).toHaveAttribute(
      "data-source-type",
      "call_execution",
    );
    expect(screen.getByTestId("add-to-queue-dialog")).toHaveAttribute(
      "data-source-ids",
      "call-execution-1",
    );
  });
});

describe("VoiceDetailDrawerV2 share resource", () => {
  it("shares an Observe voice call as its trace", () => {
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "project",
          id: "trace-1",
          trace_id: "trace-1",
          project_id: "project-1",
        }}
        onClose={vi.fn()}
      />,
    );

    const dialog = screen.getByTestId("share-dialog");
    expect(dialog).toHaveAttribute("data-resource-type", "trace");
    expect(dialog).toHaveAttribute("data-resource-id", "trace-1");
    // A dashboard URL needs sign-in, so it is never offered as a share link.
    expect(dialog).toHaveAttribute("data-fallback-url", "");
  });

  it("shares a simulation voice call as its call execution", () => {
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "simulate",
          origin: "simulate",
          id: "call-execution-1",
          simulation_call_type: "voice",
        }}
        onClose={vi.fn()}
      />,
    );

    const dialog = screen.getByTestId("share-dialog");
    expect(dialog).toHaveAttribute("data-resource-type", "call_execution");
    expect(dialog).toHaveAttribute("data-resource-id", "call-execution-1");
    expect(dialog).toHaveAttribute("data-fallback-url", "");
  });

  it("shares a simulation call by its call execution even when it has a trace", () => {
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "simulate",
          id: "call-execution-1",
          trace_id: "trace-9",
          project_id: "project-1",
        }}
        onClose={vi.fn()}
      />,
    );

    const dialog = screen.getByTestId("share-dialog");
    expect(dialog).toHaveAttribute("data-resource-type", "call_execution");
    expect(dialog).toHaveAttribute("data-resource-id", "call-execution-1");
  });
});

describe("VoiceDetailDrawerV2 load error", () => {
  const callData = {
    module: "project",
    id: "trace-1",
    trace_id: "trace-1",
    project_id: "project-1",
  };

  const renderDrawer = (props) => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const ui = (nextProps) => (
      <QueryClientProvider client={queryClient}>
        <VoiceDetailDrawerV2 data={callData} onClose={vi.fn()} {...nextProps} />
      </QueryClientProvider>
    );
    const view = render(ui(props));
    return {
      ...view,
      rerenderWith: (nextProps) => view.rerender(ui(nextProps)),
    };
  };

  it("shows an error with a Retry in place of the call panels", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const onClose = vi.fn();
    const onNext = vi.fn();

    renderDrawer({ loadError: true, onRetry, onClose, onNext, hasNext: true });

    expect(screen.getByTestId("voice-detail-load-error")).toBeInTheDocument();
    expect(screen.getByText("Couldn't load call details")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Something went wrong while loading this call. Please try again.",
      ),
    ).toBeInTheDocument();
    // The panels are stubbed in this file, so their absence is what shows the
    // list row's recording fields are not rendered.
    expect(screen.queryByTestId("voice-left-panel")).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Open queue action" }),
    ).toBeNull();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);

    // The header stays usable while the error shows.
    await user.click(screen.getByRole("button", { name: "Next call (↓)" }));
    expect(onNext).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("shows the skeleton while a retry loads, then the call once it loads", () => {
    const { rerenderWith } = renderDrawer({
      loadError: true,
      onRetry: vi.fn(),
    });
    expect(screen.getByTestId("voice-detail-load-error")).toBeInTheDocument();

    rerenderWith({ loadError: true, isLoading: true, onRetry: vi.fn() });
    expect(screen.getByLabelText("Loading call")).toBeInTheDocument();
    expect(screen.queryByTestId("voice-detail-load-error")).toBeNull();

    rerenderWith({ loadError: false, isLoading: false, onRetry: vi.fn() });
    expect(screen.queryByTestId("voice-detail-load-error")).toBeNull();
    expect(screen.queryByLabelText("Loading call")).toBeNull();
    expect(screen.getByTestId("voice-left-panel")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Open queue action" }),
    ).toBeInTheDocument();
  });
});

describe("VoiceDetailDrawerV2 Imagine views", () => {
  it("opens the view an Imagine tab just saved", () => {
    mocks.savedViews = [];
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "project",
          id: "trace-1",
          trace_id: "trace-1",
          project_id: "project-1",
        }}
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
});

describe("VoiceDetailDrawerV2 status chip", () => {
  const lastRightPanelProps = () => mocks.rightPanelProps.mock.calls.at(-1)[0];

  it("passes hideStatusChip through to the right panel", () => {
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{ module: "simulate", id: "call-1", status: "completed" }}
        onClose={vi.fn()}
        hideStatusChip
      />,
    );

    expect(lastRightPanelProps().hideStatusChip).toBe(true);
  });

  it("keeps the right panel's Status chip by default", () => {
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{ module: "simulate", id: "call-1", status: "completed" }}
        onClose={vi.fn()}
      />,
    );

    expect(lastRightPanelProps().hideStatusChip).toBe(false);
  });
});

describe("VoiceDetailDrawerV2 viewer write guard", () => {
  beforeEach(() => {
    mocks.canEdit = true;
  });

  it("ignores write actions when canEdit is false", () => {
    mocks.canEdit = false;
    const onAnnotate = vi.fn();
    renderWithClient(
      <VoiceDetailDrawerV2
        data={{
          module: "project",
          id: "call-1",
          trace_id: "trace-1",
          status: "completed",
        }}
        onClose={vi.fn()}
        onAnnotate={onAnnotate}
      />,
    );

    const onAction = mocks.rightPanelProps.mock.calls.at(-1)[0].onAction;
    act(() => {
      onAction("annotate");
      onAction("queue");
      onAction("tags");
      onAction("dataset");
    });

    expect(onAnnotate).not.toHaveBeenCalled();
    expect(screen.getByTestId("add-to-queue-dialog")).toHaveAttribute(
      "data-open",
      "false",
    );
  });
});

describe("VoiceDetailDrawerV2 Add tags popover", () => {
  const tagA = { name: "A", color: "#888" };
  const tagB = { name: "B", color: "#888" };

  beforeEach(() => {
    mocks.canEdit = true;
  });

  it("seeds AddTagsPopover from trace detail tags once loaded", async () => {
    const user = userEvent.setup();
    mocks.addTagsPopoverProps.mockClear();
    mocks.useGetTraceDetail.mockClear();
    mocks.useGetTraceDetail.mockReturnValue({
      data: { trace: { tags: [tagA, tagB] } },
      isSuccess: true,
      isPlaceholderData: false,
    });

    renderWithClient(
      <VoiceDetailDrawerV2
        data={{ module: "project", trace_id: "t1", project_id: "p1" }}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Open tags action" }));

    expect(screen.getByTestId("add-tags-popover")).toHaveAttribute(
      "data-trace-id",
      "t1",
    );
    const lastProps = mocks.addTagsPopoverProps.mock.lastCall[0];
    expect(lastProps.currentTags).toEqual([tagA, tagB]);
    expect(lastProps.traceId).toBe("t1");
  });

  it("does not render AddTagsPopover while loading or after a failed trace detail fetch", async () => {
    const user = userEvent.setup();

    for (const queryState of [
      { data: undefined, isLoading: true, isSuccess: false },
      { data: undefined, isLoading: false, isError: true, isSuccess: false },
    ]) {
      mocks.useGetTraceDetail.mockReturnValue(queryState);

      const { unmount } = renderWithClient(
        <VoiceDetailDrawerV2
          data={{ module: "project", trace_id: "t1", project_id: "p1" }}
          onClose={vi.fn()}
        />,
      );

      await user.click(
        screen.getByRole("button", { name: "Open tags action" }),
      );
      expect(screen.queryByTestId("add-tags-popover")).toBeNull();
      unmount();
    }
  });

  it("does not render AddTagsPopover or fetch trace detail for simulate calls", async () => {
    const user = userEvent.setup();
    mocks.useGetTraceDetail.mockClear();
    mocks.useGetTraceDetail.mockReturnValue({
      data: undefined,
      isLoading: false,
      isSuccess: false,
    });

    renderWithClient(
      <VoiceDetailDrawerV2
        data={{ module: "simulate", trace_id: "t1", tags: [tagA] }}
        onClose={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Open tags action" }));

    expect(screen.queryByTestId("add-tags-popover")).toBeNull();
    expect(mocks.useGetTraceDetail).toHaveBeenCalledWith(null, {
      projectId: undefined,
    });
  });
});
