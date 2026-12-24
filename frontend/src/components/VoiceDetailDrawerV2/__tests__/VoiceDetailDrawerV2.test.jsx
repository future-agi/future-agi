/* eslint-disable react/prop-types */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, userEvent } from "src/utils/test-utils";
import VoiceDetailDrawerV2 from "../VoiceDetailDrawerV2";

const mocks = vi.hoisted(() => ({
  savedViews: [],
  toolbarProps: vi.fn(),
  imagineProps: vi.fn(),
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

vi.mock("../VoiceRightPanel", () => ({
  default: ({ onAction }) => (
    <button type="button" onClick={() => onAction("queue")}>
      Open queue action
    </button>
  ),
}));

vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: ({ sourceType, sourceIds }) => (
      <div
        data-testid="add-to-queue-dialog"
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

describe("VoiceDetailDrawerV2 stepping between calls with Imagine open", () => {
  // An opened call with its detail, then the next call as the list gives it
  // and as its detail completes it.
  const firstCall = {
    module: "project",
    id: "trace-1",
    trace_id: "trace-1",
    project_id: "project-1",
    status: "completed",
    call_summary: "The caller booked a table.",
    transcript: [{ speaker_role: "user", message: "A table for two" }],
  };
  const nextRow = {
    module: "project",
    id: "trace-2",
    trace_id: "trace-2",
    project_id: "project-1",
    status: "completed",
  };
  const nextCall = {
    ...nextRow,
    call_summary: "The caller cancelled.",
    transcript: [{ speaker_role: "user", message: "Cancel it, please" }],
  };

  const openDrawer = () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const ui = (props) => (
      <QueryClientProvider client={queryClient}>
        <VoiceDetailDrawerV2 data={firstCall} onClose={vi.fn()} {...props} />
      </QueryClientProvider>
    );
    const view = render(ui());
    return { show: (props) => view.rerender(ui(props)) };
  };
  const toolbar = () => mocks.toolbarProps.mock.lastCall[0];
  const imagine = () => mocks.imagineProps.mock.lastCall[0];
  const imagineTab = () => screen.queryByTestId("imagine-tab");
  const skeleton = () => screen.queryByLabelText("Loading call");
  const loadErrorState = () => screen.queryByTestId("voice-detail-load-error");

  beforeEach(() => {
    mocks.savedViews = [];
  });

  it("keeps an unsaved view mounted, on the next call's own data", () => {
    const { show } = openDrawer();
    act(() => toolbar().onCreateImagineTab());
    // The same element later on means the tab was never unmounted, so its
    // charts, its chat and a reply still being written are all kept.
    const tab = imagineTab();
    expect(tab).toBeVisible();
    expect(imagine().traceData.trace.call_summary).toBe(firstCall.call_summary);

    show({ data: nextRow, isLoading: true });
    expect(imagineTab()).toBe(tab);
    expect(tab).toBeVisible();
    expect(skeleton()).toBeNull();
    expect(imagine().traceId).toBe("trace-2");
    expect(imagine().traceData.trace.id).toBe("trace-2");
    expect(imagine().traceData.trace.call_summary).toBeUndefined();
    expect(imagine().traceData.transcript).toEqual([]);

    show({ data: nextCall });
    expect(imagineTab()).toBe(tab);
    expect(imagine().traceData.trace.call_summary).toBe(nextCall.call_summary);
    expect(imagine().traceData.transcript).toEqual(nextCall.transcript);
  });

  it("shows the error in place of an unsaved view, and keeps the view", async () => {
    const user = userEvent.setup();
    const onRetry = vi.fn();
    const { show } = openDrawer();
    act(() => toolbar().onCreateImagineTab());
    const tab = imagineTab();

    show({ data: nextRow, isLoading: true, onRetry });
    show({ data: nextRow, loadError: true, onRetry });
    expect(loadErrorState()).toBeVisible();
    expect(tab).not.toBeVisible();
    expect(skeleton()).toBeNull();
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);

    // A retry reads as loading, with no error
    show({ data: nextRow, isLoading: true, onRetry });
    expect(loadErrorState()).toBeNull();
    expect(imagineTab()).toBe(tab);
    expect(tab).toBeVisible();

    // It fails again, and the user goes back to the call the view was built on
    show({ data: nextRow, loadError: true, onRetry });
    expect(loadErrorState()).toBeVisible();
    show({ data: firstCall });
    expect(loadErrorState()).toBeNull();
    expect(imagineTab()).toBe(tab);
    expect(tab).toBeVisible();
    expect(imagine().traceId).toBe("trace-1");
  });

  it("holds a saved view back until the next call has loaded", () => {
    mocks.savedViews = [
      {
        id: "view-1",
        name: "Latency",
        tab_type: "imagine",
        config: { widgets: [], conversation_id: "conv-1" },
      },
    ];
    const { show } = openDrawer();
    act(() => toolbar().onTabChange("view-1"));
    expect(imagineTab()).toBeVisible();

    show({ data: nextRow, isLoading: true });
    expect(skeleton()).toBeInTheDocument();
    expect(imagineTab()).toBeNull();

    show({ data: nextRow, loadError: true });
    expect(loadErrorState()).toBeVisible();
    expect(imagineTab()).toBeNull();

    show({ data: nextCall });
    expect(imagineTab()).toBeVisible();
    expect(imagine().savedViewId).toBe("view-1");
  });

  it("closes the drawer and the unsaved view while a call loads", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const { show } = openDrawer();
    act(() => toolbar().onCreateImagineTab());
    show({ data: nextRow, isLoading: true, onClose });

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalledTimes(1);

    act(() => toolbar().onCloseTab("__new_imagine__"));
    expect(imagineTab()).toBeNull();
    expect(skeleton()).toBeInTheDocument();
  });
});
