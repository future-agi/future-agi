import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import axios from "src/utils/axios";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn((_message, opts) => opts?.key ?? "toast-key"),
}));
const { enqueueSnackbar } = await import("notistack");

// The shared cancel hook (POST test-executions/{id}/cancel/) — mocked so tests
// can drive synchronous success/error or pending in-flight states.
let cancelOutcome = "success";
let cancelError = new Error("nope");
let cancelPending = false;
let latestCancelHookOptions;
const cancelMutate = vi.fn((id, opts) => {
  if (cancelOutcome === "pending") return;
  if (cancelOutcome === "success") {
    latestCancelHookOptions?.onSuccess?.(undefined, id);
    opts?.onSuccess?.();
  } else {
    opts?.onError?.(cancelError);
  }
});
const useCancelExecution = vi.fn((hookOptions) => {
  latestCancelHookOptions = hookOptions;
  return {
    mutate: cancelMutate,
    isPending: cancelPending,
  };
});
vi.mock("src/sections/common/simulation/hooks/useCancelExecution", () => ({
  useCancelExecution,
}));

const { default: StopRunControl } = await import("../StopRunControl");
const { default: useSimulationAccess } = await import(
  "../../../hooks/useSimulationAccess"
);

let client;
const renderControl = (props, wrap = (node) => node) => {
  client = new QueryClient();
  return render(
    <QueryClientProvider client={client}>
      {wrap(<StopRunControl {...props} />)}
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  cancelOutcome = "success";
  cancelError = new Error("nope");
  cancelPending = false;
  latestCancelHookOptions = undefined;
  cancelMutate.mockClear();
  useCancelExecution.mockClear();
  enqueueSnackbar.mockClear();
  vi.mocked(useSimulationAccess).mockReturnValue({
    canEdit: true,
    canRun: true,
  });
});

describe("StopRunControl", () => {
  it("renders nothing for a run that can't be stopped", () => {
    const { container } = renderControl({
      executionId: "ex-1",
      stoppable: false,
    });
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing without an execution id", () => {
    const { container } = renderControl({
      executionId: undefined,
      stoppable: true,
    });
    expect(container).toBeEmptyDOMElement();
  });

  it("confirms first, then cancels the execution and refreshes both v3 and live run queries when liveViewEnabled is true", () => {
    const onStopRequested = vi.fn();
    renderControl({
      executionId: "ex-1",
      stoppable: true,
      liveViewEnabled: true,
      onStopRequested,
    });
    const spy = vi.spyOn(client, "invalidateQueries");

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    expect(screen.getByText("Stop this run?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "No new calls start. Calls in progress end; finished ones are kept. You can retry the unfinished ones after.",
      ),
    ).toBeInTheDocument();
    expect(cancelMutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(cancelMutate).toHaveBeenCalledWith("ex-1", expect.any(Object));
    expect(spy).toHaveBeenCalledWith({ queryKey: ["run-test-executions"] });
    expect(spy).toHaveBeenCalledWith({
      queryKey: ["simulation-run-results-v3", "ex-1"],
    });
    expect(spy).toHaveBeenCalledWith({
      queryKey: ["simulation-live-run", "ex-1"],
    });
    expect(onStopRequested).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("restores origin/dev confirmation copy and Cancelling the run toast when liveViewEnabled is false", () => {
    renderControl({
      executionId: "ex-1",
      stoppable: true,
      liveViewEnabled: false,
    });
    const spy = vi.spyOn(client, "invalidateQueries");

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    expect(screen.getByText("Stop this run?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "The simulation will be cancelled and won't finish. Results it has already produced are kept.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/retry the unfinished ones/i),
    ).not.toBeInTheDocument();
    expect(cancelMutate).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(cancelMutate).toHaveBeenCalledWith("ex-1", expect.any(Object));
    expect(spy).toHaveBeenCalledWith({ queryKey: ["run-test-executions"] });
    expect(spy).toHaveBeenCalledWith({
      queryKey: ["simulation-run-results-v3", "ex-1"],
    });
    expect(spy).not.toHaveBeenCalledWith({
      queryKey: ["simulation-live-run", "ex-1"],
    });
    expect(enqueueSnackbar).toHaveBeenCalledWith("Cancelling the run", {
      variant: "success",
    });
  });

  it("defaults to flag-off copy and toast when liveViewEnabled is omitted", () => {
    renderControl({
      executionId: "ex-default",
      stoppable: true,
    });

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    expect(
      screen.getByText(
        "The simulation will be cancelled and won't finish. Results it has already produced are kept.",
      ),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(enqueueSnackbar).toHaveBeenCalledWith("Cancelling the run", {
      variant: "success",
    });
  });

  it("disables immediately once stop is confirmed and stays disabled after success", async () => {
    renderControl({
      executionId: "ex-1",
      stoppable: true,
      label: "Stop run",
    });

    const stopButton = screen.getByRole("button", { name: "Stop simulation" });
    expect(stopButton).toBeEnabled();

    fireEvent.click(stopButton);
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));

    expect(stopButton).toBeDisabled();
    expect(stopButton).toHaveTextContent("Stop requested");

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    fireEvent.click(stopButton);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(cancelMutate).toHaveBeenCalledTimes(1);
  });

  it("disables immediately while a cancel request is in flight", () => {
    cancelOutcome = "pending";
    renderControl({
      executionId: "ex-1",
      stoppable: true,
      label: "Stop run",
    });

    const stopButton = screen.getByRole("button", { name: "Stop simulation" });
    fireEvent.click(stopButton);
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));

    expect(stopButton).toBeDisabled();
    expect(cancelMutate).toHaveBeenCalledTimes(1);
  });

  it("shows Stopping… and disables when mutation isPending is true", () => {
    cancelPending = true;
    renderControl({
      executionId: "ex-1",
      stoppable: true,
      label: "Stop run",
    });

    const stopButton = screen.getByRole("button", { name: "Stop simulation" });
    expect(stopButton).toBeDisabled();
    expect(stopButton).toHaveTextContent("Stopping…");
  });

  it("renders disabled with Stop requested when runStatus is stop_requested", () => {
    renderControl({
      executionId: "ex-1",
      runStatus: LIVE_RUN_STATUS.STOP_REQUESTED,
      label: "Stop run",
    });

    const stopButton = screen.getByRole("button", { name: "Stop simulation" });
    expect(stopButton).toBeDisabled();
    expect(stopButton).toHaveTextContent("Stop requested");

    fireEvent.click(stopButton);
    expect(screen.queryByText("Stop this run?")).not.toBeInTheDocument();
    expect(cancelMutate).not.toHaveBeenCalled();
  });

  it("renders enabled for queued/running runStatus and nothing for terminal live statuses", () => {
    const { rerender, container } = renderControl({
      executionId: "ex-1",
      runStatus: LIVE_RUN_STATUS.RUNNING,
      label: "Stop run",
    });
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toBeEnabled();

    for (const terminalStatus of [
      LIVE_RUN_STATUS.STOPPED,
      LIVE_RUN_STATUS.STOP_UNCONFIRMED,
      LIVE_RUN_STATUS.CLEANUP_FAILED,
      LIVE_RUN_STATUS.COMPLETED,
      LIVE_RUN_STATUS.FAILED,
      LIVE_RUN_STATUS.INTERRUPTED,
    ]) {
      rerender(
        <QueryClientProvider client={client}>
          <StopRunControl
            executionId="ex-1"
            runStatus={terminalStatus}
            label="Stop run"
          />
        </QueryClientProvider>,
      );
      expect(container).toBeEmptyDOMElement();
    }
  });

  it("re-enables when a stop request fails so the user can try again", () => {
    cancelOutcome = "error";
    renderControl({ executionId: "ex-1", stoppable: true });
    const stopButton = screen.getByRole("button", { name: "Stop simulation" });
    fireEvent.click(stopButton);
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringMatching(/couldn.t stop/i),
      { variant: "error" },
    );
    expect(stopButton).toBeEnabled();
  });

  it("says why when the server won't stop a run that is being graded again", () => {
    cancelOutcome = "error";
    cancelError = {
      statusCode: 409,
      message: "Grading can't be stopped. It finishes on its own.",
    };
    renderControl({ executionId: "ex-1", stoppable: true });
    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Grading can't be stopped. It finishes on its own.",
      { variant: "error" },
    );
  });

  it("shows its own error, so the app-wide error toast stays quiet", () => {
    renderControl({ executionId: "ex-1", stoppable: true });
    expect(useCancelExecution).toHaveBeenCalledWith(
      expect.objectContaining({ errorHandled: true }),
    );
  });

  it("keeps the generic line for any other failure", () => {
    cancelOutcome = "error";
    cancelError = { statusCode: 500, message: "Failed to cancel test: boom" };
    renderControl({ executionId: "ex-1", stoppable: true });
    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Couldn't stop the run. Try again",
      { variant: "error" },
    );
  });

  it("is locked for a Viewer, says why, and never cancels", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    const user = userEvent.setup();
    renderControl({ executionId: "ex-1", stoppable: true });

    const stop = screen.getByRole("button", { name: "Stop simulation" });
    expect(stop).toBeDisabled();
    await user.tab();
    expect(stop.parentElement).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "You don't have permission to stop runs.",
    );
    fireEvent.click(stop);
    expect(screen.queryByText("Stop this run?")).not.toBeInTheDocument();
    expect(cancelMutate).not.toHaveBeenCalled();
  });

  it("does not open the surrounding row when clicked", () => {
    const onRowClick = vi.fn();
    renderControl({ executionId: "ex-1", stoppable: true }, (node) => (
      <div onClick={onRowClick} role="presentation">
        {node}
      </div>
    ));
    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(onRowClick).not.toHaveBeenCalled();
  });

  it("switches immediately to Stop requested with no success toast and unmounts cleanly once terminal", async () => {
    const { rerender, container } = renderControl({
      executionId: "ex-dismiss",
      stoppable: true,
      liveViewEnabled: true,
      runStatus: LIVE_RUN_STATUS.RUNNING,
    });

    const stopButton = screen.getByRole("button", { name: "Stop simulation" });
    fireEvent.click(stopButton);
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(stopButton).toHaveTextContent("Stop requested");
    expect(stopButton).toBeDisabled();

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    rerender(
      <QueryClientProvider client={client}>
        <StopRunControl
          executionId="ex-dismiss"
          stoppable={false}
          runStatus={LIVE_RUN_STATUS.STOP_REQUESTED}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByRole("button", { name: "Stop simulation" }),
    ).toBeDisabled();

    rerender(
      <QueryClientProvider client={client}>
        <StopRunControl
          executionId="ex-dismiss"
          stoppable={false}
          runStatus={LIVE_RUN_STATUS.STOP_UNCONFIRMED}
        />
      </QueryClientProvider>,
    );
    expect(container).toBeEmptyDOMElement();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("ignores stale success and error UI callbacks when executionId switches while cancel is in flight, while keeping Run A cache invalidation", async () => {
    const callbacksByRun = {};
    cancelMutate
      .mockImplementationOnce((id, opts) => {
        callbacksByRun[id] = opts;
      })
      .mockImplementationOnce((id, opts) => {
        callbacksByRun[id] = opts;
      });
    const onStopRequestedA = vi.fn();
    const onStopRequestedB = vi.fn();

    const { rerender } = renderControl({
      executionId: "ex-a",
      stoppable: true,
      liveViewEnabled: true,
      runStatus: LIVE_RUN_STATUS.RUNNING,
      onStopRequested: onStopRequestedA,
    });
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(callbacksByRun["ex-a"]).toBeDefined();

    // Switch to Run B before Run A's cancel mutation resolves.
    rerender(
      <QueryClientProvider client={client}>
        <StopRunControl
          executionId="ex-b"
          stoppable
          liveViewEnabled
          runStatus={LIVE_RUN_STATUS.RUNNING}
          onStopRequested={onStopRequestedB}
        />
      </QueryClientProvider>,
    );

    const buttonForB = await screen.findByRole("button", {
      name: "Stop simulation",
    });
    expect(buttonForB).toBeEnabled();

    // Run A resolves after switching to Run B: hook-level cache invalidation still targets Run A,
    // while stale snackbar / onStopRequested UI side effects are suppressed.
    latestCancelHookOptions?.onSuccess?.(undefined, "ex-a");
    callbacksByRun["ex-a"].onSuccess();
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["run-test-executions"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["simulation-run-results-v3", "ex-a"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["simulation-live-run", "ex-a"],
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(onStopRequestedA).not.toHaveBeenCalled();
    expect(onStopRequestedB).not.toHaveBeenCalled();

    // Stale onError from Run B still surfaces the error toast while skipping local state updates on Run C.
    fireEvent.click(buttonForB);
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(callbacksByRun["ex-b"]).toBeDefined();

    rerender(
      <QueryClientProvider client={client}>
        <StopRunControl
          executionId="ex-c"
          stoppable
          runStatus={LIVE_RUN_STATUS.RUNNING}
        />
      </QueryClientProvider>,
    );

    callbacksByRun["ex-b"].onError(new Error("boom"));
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Couldn't stop the run. Try again",
      { variant: "error" },
    );
    expect(
      await screen.findByRole("button", { name: "Stop simulation" }),
    ).toBeEnabled();
  });

  it("still shows the error toast when Stop fails after navigating away (unmount)", () => {
    let capturedCallbacks = null;
    cancelMutate.mockImplementationOnce((_id, opts) => {
      capturedCallbacks = opts;
    });

    const { unmount } = renderControl({
      executionId: "ex-unmount",
      stoppable: true,
      runStatus: LIVE_RUN_STATUS.RUNNING,
    });

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(capturedCallbacks).toBeDefined();

    unmount();

    const conflictError = Object.assign(new Error("Run already finished"), {
      statusCode: 409,
    });
    capturedCallbacks.onError(conflictError);

    expect(enqueueSnackbar).toHaveBeenCalledWith("Run already finished", {
      variant: "error",
    });
  });

  it("preserves Run A cache invalidation via real useMutation hook-level onSuccess when Run B is submitted before Run A resolves", async () => {
    const actualHookModule = await vi.importActual(
      "src/sections/common/simulation/hooks/useCancelExecution",
    );
    const createDeferred = () => {
      let resolve;
      const promise = new Promise((res) => {
        resolve = res;
      });
      return { promise, resolve };
    };
    const deferredA = createDeferred();
    const deferredB = createDeferred();
    const axiosPostSpy = vi
      .spyOn(axios, "post")
      .mockImplementationOnce(() => deferredA.promise)
      .mockImplementationOnce(() => deferredB.promise);

    useCancelExecution.mockImplementation((opts) =>
      actualHookModule.useCancelExecution(opts),
    );
    const onStopRequestedA = vi.fn();
    const onStopRequestedB = vi.fn();

    try {
      const { rerender } = renderControl({
        executionId: "ex-real-a",
        stoppable: true,
        liveViewEnabled: true,
        runStatus: LIVE_RUN_STATUS.RUNNING,
        onStopRequested: onStopRequestedA,
      });
      const invalidateSpy = vi.spyOn(client, "invalidateQueries");

      fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
      fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
      await waitFor(() => expect(axiosPostSpy).toHaveBeenCalledTimes(1));

      // Switch to Run B and submit Run B BEFORE Run A settles (replacing TanStack's per-call observer).
      rerender(
        <QueryClientProvider client={client}>
          <StopRunControl
            executionId="ex-real-b"
            stoppable
            liveViewEnabled
            runStatus={LIVE_RUN_STATUS.RUNNING}
            onStopRequested={onStopRequestedB}
          />
        </QueryClientProvider>,
      );

      const buttonForB = await screen.findByRole("button", {
        name: "Stop simulation",
      });
      expect(buttonForB).toBeEnabled();
      fireEvent.click(buttonForB);
      fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
      await waitFor(() => expect(axiosPostSpy).toHaveBeenCalledTimes(2));

      // Resolve Run A while Run B is the active per-call observer.
      deferredA.resolve({ data: {} });
      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ["simulation-live-run", "ex-real-a"],
        });
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["simulation-run-results-v3", "ex-real-a"],
      });
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["run-test-executions"],
      });
      expect(onStopRequestedA).not.toHaveBeenCalled();
      expect(onStopRequestedB).not.toHaveBeenCalled();
      expect(enqueueSnackbar).not.toHaveBeenCalled();

      // Now resolve Run B and verify both Run B cache invalidation and UI callbacks fire.
      deferredB.resolve({ data: {} });
      await waitFor(() => {
        expect(invalidateSpy).toHaveBeenCalledWith({
          queryKey: ["simulation-live-run", "ex-real-b"],
        });
      });
      expect(onStopRequestedB).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    } finally {
      axiosPostSpy.mockRestore();
      useCancelExecution.mockImplementation((hookOptions) => {
        latestCancelHookOptions = hookOptions;
        return {
          mutate: cancelMutate,
          isPending: cancelPending,
        };
      });
    }
  });
});
