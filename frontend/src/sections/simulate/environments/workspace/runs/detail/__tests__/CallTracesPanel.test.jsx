import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  store: {},
  drawerProps: vi.fn(),
}));

vi.mock("src/sections/projects/LLMTracing/states", () => ({
  useLLMTracingStoreShallow: (selector) => selector(mocks.store),
}));

vi.mock("src/sections/projects/LLMTracing/LLMTracingTraceDetailDrawer", () => ({
  default: (props) => {
    mocks.drawerProps(props);
    return <div data-testid="trace-drawer" />;
  },
}));

import CallTracesPanel from "../CallTracesPanel";
import { CALL_TRACES_COPY } from "../callTraces.constants";

const TRACES = [
  {
    traceId: "trace-2",
    name: "book_ride",
    startTime: "2026-10-15T10:02:00Z",
    status: "OK",
    latencyMs: 1830,
  },
  {
    traceId: "trace-1",
    name: "verify_identity",
    startTime: "2026-10-15T10:01:00Z",
    status: "ERROR",
    latencyMs: 420,
  },
];

const renderPanel = (props) =>
  render(
    <CallTracesPanel traces={TRACES} projectId="hidden-project" {...props} />,
  );

describe("CallTracesPanel", () => {
  beforeEach(() => {
    mocks.drawerProps.mockReset();
    mocks.store = {
      setTraceDetailDrawerOpen: vi.fn(),
      setVisibleTraces: vi.fn(),
      resetStates: vi.fn(),
    };
  });

  it("lists the call's traces and keeps the drawer's prev/next to them", () => {
    renderPanel();

    expect(screen.getByText("book_ride")).toBeInTheDocument();
    expect(screen.getByText("verify_identity")).toBeInTheDocument();
    expect(screen.getByText("1.8s")).toBeInTheDocument();
    expect(mocks.store.setVisibleTraces).toHaveBeenLastCalledWith([
      { traceId: "trace-2", projectId: "hidden-project" },
      { traceId: "trace-1", projectId: "hidden-project" },
    ]);
  });

  it("opens the read-only trace drawer on the answer's project, for the run", () => {
    renderPanel({ testExecutionId: "run-1" });
    fireEvent.click(screen.getByText("verify_identity"));

    expect(mocks.store.setTraceDetailDrawerOpen).toHaveBeenCalledWith({
      traceId: "trace-1",
      projectId: "hidden-project",
      testExecutionId: "run-1",
    });
    expect(screen.getByTestId("trace-drawer")).toBeInTheDocument();
    expect(mocks.drawerProps.mock.lastCall[0]).toMatchObject({
      readOnly: true,
    });
  });

  it("opens the trace a Participants step asked for", () => {
    renderPanel({
      testExecutionId: "run-1",
      openTrace: { traceId: "trace-1" },
    });
    expect(mocks.store.setTraceDetailDrawerOpen).toHaveBeenCalledWith({
      traceId: "trace-1",
      projectId: "hidden-project",
      testExecutionId: "run-1",
    });
  });

  it("opens the asked-for trace at the step's span when it has one", () => {
    renderPanel({
      testExecutionId: "run-1",
      openTrace: { traceId: "trace-1", spanId: "span-7" },
    });
    expect(mocks.store.setTraceDetailDrawerOpen).toHaveBeenCalledWith({
      traceId: "trace-1",
      projectId: "hidden-project",
      testExecutionId: "run-1",
      spanId: "span-7",
    });
  });

  it("does not reopen the asked-for trace when the call's traces refresh", () => {
    const { rerender } = renderPanel({
      testExecutionId: "run-1",
      openTrace: { traceId: "trace-1" },
    });
    rerender(
      <CallTracesPanel
        traces={[...TRACES]}
        projectId="hidden-project"
        testExecutionId="run-1"
        openTrace={{ traceId: "trace-1" }}
      />,
    );
    expect(mocks.store.setTraceDetailDrawerOpen).toHaveBeenCalledTimes(1);
  });

  it("opens nothing when no trace was asked for", () => {
    renderPanel({ testExecutionId: "run-1" });
    expect(mocks.store.setTraceDetailDrawerOpen).not.toHaveBeenCalled();
  });

  it("clears the trace drawer state and its URL key when it unmounts", () => {
    const { unmount } = renderPanel();
    expect(mocks.store.resetStates).not.toHaveBeenCalled();
    expect(mocks.store.setTraceDetailDrawerOpen).not.toHaveBeenCalled();

    unmount();

    expect(mocks.store.resetStates).toHaveBeenCalledTimes(1);
    expect(mocks.store.setTraceDetailDrawerOpen).toHaveBeenCalledWith(null);
  });

  it("tells its owner while it is mounted", () => {
    const onMountedChange = vi.fn();
    const { unmount } = renderPanel({ onMountedChange });
    expect(onMountedChange.mock.calls).toEqual([[true]]);

    unmount();

    expect(onMountedChange.mock.calls).toEqual([[true], [false]]);
  });

  it("names a trace whose root span is not stored yet by its id", () => {
    renderPanel({
      traces: [
        {
          traceId: "trace-9",
          name: null,
          startTime: null,
          status: null,
          latencyMs: null,
        },
      ],
    });

    expect(screen.getByText("Root span not stored yet")).toBeInTheDocument();
    expect(screen.getByText("trace-9")).toBeInTheDocument();
  });

  it("says only that the call has no trace", () => {
    const { container } = renderPanel({ traces: [] });

    expect(screen.getByText("No trace for this call")).toBeInTheDocument();
    expect(container.textContent).toBe("No trace for this call");
    expect(mocks.store.setVisibleTraces).toHaveBeenLastCalledWith([]);
  });

  it("says when the traces could not be read", () => {
    renderPanel({ traces: [], projectId: null, isError: true });

    expect(
      screen.getByText("Couldn't load this call's traces."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("trace-drawer")).toBeNull();
  });

  it("keeps the rows it has when a background refetch fails, and says the refresh failed", () => {
    renderPanel({ isError: true });

    expect(screen.getByText("book_ride")).toBeInTheDocument();
    expect(screen.queryByText(CALL_TRACES_COPY.error)).not.toBeInTheDocument();
    expect(
      screen.getByText(CALL_TRACES_COPY.refreshError),
    ).toBeInTheDocument();
  });

  it("shows the error words only when there is nothing to show", () => {
    renderPanel({ isError: true, traces: [] });

    expect(screen.getByText(CALL_TRACES_COPY.error)).toBeInTheDocument();
  });

  describe("reading again", () => {
    const retryButton = () => screen.queryByRole("button", { name: "Retry" });

    it("offers no Retry when its owner gives no way to read again", () => {
      renderPanel({ traces: [], projectId: null, isError: true });

      expect(screen.getByText(CALL_TRACES_COPY.error)).toBeInTheDocument();
      expect(retryButton()).toBeNull();
    });

    it("reads the call's traces again from Retry, passing no arguments", () => {
      const onRetry = vi.fn();
      renderPanel({ traces: [], projectId: null, isError: true, onRetry });

      fireEvent.click(retryButton());

      expect(onRetry.mock.calls).toEqual([[]]);
    });

    it("shows the loader in place of the error and Retry while a retry reads", () => {
      renderPanel({
        traces: [],
        projectId: null,
        isError: true,
        isFetching: true,
        onRetry: vi.fn(),
      });

      expect(
        screen.getByRole("progressbar", { name: CALL_TRACES_COPY.loading }),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(CALL_TRACES_COPY.error),
      ).not.toBeInTheDocument();
      expect(retryButton()).toBeNull();
    });

    it("shows the loader, not that there is no trace, while nothing has been read yet", () => {
      renderPanel({
        traces: [],
        projectId: null,
        isLoading: true,
        isFetching: true,
        onRetry: vi.fn(),
      });

      expect(
        screen.getByRole("progressbar", { name: CALL_TRACES_COPY.loading }),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(CALL_TRACES_COPY.empty),
      ).not.toBeInTheDocument();
    });

    it("shows the loader, not that there is no trace, on an offline paused first read", () => {
      renderPanel({
        traces: [],
        projectId: null,
        isLoading: true,
        isFetching: false,
        onRetry: vi.fn(),
      });

      expect(
        screen.getByRole("progressbar", { name: CALL_TRACES_COPY.loading }),
      ).toBeInTheDocument();
      expect(
        screen.queryByText(CALL_TRACES_COPY.empty),
      ).not.toBeInTheDocument();
    });

    it("keeps saying there is no trace while an empty result refreshes", () => {
      renderPanel({ traces: [], isFetching: true, onRetry: vi.fn() });

      expect(screen.getByText(CALL_TRACES_COPY.empty)).toBeInTheDocument();
      expect(screen.queryByRole("progressbar")).toBeNull();
      expect(retryButton()).toBeNull();
    });

    it("reads the cached rows again from the refresh note's Retry, passing no arguments", () => {
      const onRetry = vi.fn();
      renderPanel({ isError: true, onRetry });

      expect(screen.getByText("book_ride")).toBeInTheDocument();
      expect(
        screen.getByText(CALL_TRACES_COPY.refreshError),
      ).toBeInTheDocument();
      fireEvent.click(retryButton());

      expect(onRetry.mock.calls).toEqual([[]]);
    });

    it("keeps the cached rows and drops the refresh note while that Retry reads", () => {
      renderPanel({ isError: true, isFetching: true, onRetry: vi.fn() });

      expect(screen.getByText("book_ride")).toBeInTheDocument();
      expect(
        screen.queryByText(CALL_TRACES_COPY.refreshError),
      ).not.toBeInTheDocument();
      expect(retryButton()).toBeNull();
      expect(screen.queryByRole("progressbar")).toBeNull();
    });

    it("says nothing about refreshing over rows that read fine", () => {
      renderPanel({ onRetry: vi.fn() });

      expect(screen.getByText("book_ride")).toBeInTheDocument();
      expect(
        screen.queryByText(CALL_TRACES_COPY.refreshError),
      ).not.toBeInTheDocument();
      expect(retryButton()).toBeNull();
    });
  });
});
