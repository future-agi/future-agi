import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn((_message, opts) => opts?.key ?? "toast-key"),
  closeSnackbar: vi.fn(),
}));
const { enqueueSnackbar, closeSnackbar } = await import("notistack");

// The shared cancel hook (POST test-executions/{id}/cancel/) — mocked so tests
// can drive synchronous success/error or pending in-flight states.
let cancelOutcome = "success";
let cancelError = new Error("nope");
let cancelPending = false;
const cancelMutate = vi.fn((id, opts) => {
  if (cancelOutcome === "pending") return;
  if (cancelOutcome === "success") {
    opts?.onSuccess?.();
  } else {
    opts?.onError?.(cancelError);
  }
});
const useCancelExecution = vi.fn(() => ({
  mutate: cancelMutate,
  isPending: cancelPending,
}));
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
  cancelMutate.mockClear();
  useCancelExecution.mockClear();
  enqueueSnackbar.mockClear();
  closeSnackbar.mockClear();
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

  it("confirms first, then cancels the execution and refreshes both v3 and live run queries", () => {
    const onStopRequested = vi.fn();
    renderControl({
      executionId: "ex-1",
      stoppable: true,
      onStopRequested,
    });
    const spy = vi.spyOn(client, "invalidateQueries");

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    expect(screen.getByText("Stop this run?")).toBeInTheDocument();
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
    expect(enqueueSnackbar).toHaveBeenCalledWith("Cancelling the run", {
      variant: "success",
      key: "simulate-cancelling-run:ex-1",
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
    expect(useCancelExecution).toHaveBeenCalledWith({ errorHandled: true });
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

  it("dismisses the cancelling toast when stop_requested arrives, when run transitions to terminal, and on unmount", () => {
    const { rerender, unmount } = renderControl({
      executionId: "ex-dismiss",
      stoppable: true,
      runStatus: LIVE_RUN_STATUS.RUNNING,
    });

    fireEvent.click(screen.getByRole("button", { name: "Stop simulation" }));
    fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
    expect(enqueueSnackbar).toHaveBeenCalledWith("Cancelling the run", {
      variant: "success",
      key: "simulate-cancelling-run:ex-dismiss",
    });

    closeSnackbar.mockClear();
    rerender(
      <QueryClientProvider client={client}>
        <StopRunControl
          executionId="ex-dismiss"
          stoppable={false}
          runStatus={LIVE_RUN_STATUS.STOP_REQUESTED}
        />
      </QueryClientProvider>,
    );
    expect(closeSnackbar).toHaveBeenCalledWith(
      "simulate-cancelling-run:ex-dismiss",
    );

    closeSnackbar.mockClear();
    rerender(
      <QueryClientProvider client={client}>
        <StopRunControl
          executionId="ex-dismiss"
          stoppable={false}
          runStatus={LIVE_RUN_STATUS.STOP_UNCONFIRMED}
        />
      </QueryClientProvider>,
    );
    expect(closeSnackbar).toHaveBeenCalledWith(
      "simulate-cancelling-run:ex-dismiss",
    );

    unmount();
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
          runStatus={LIVE_RUN_STATUS.RUNNING}
          onStopRequested={onStopRequestedB}
        />
      </QueryClientProvider>,
    );

    const buttonForB = await screen.findByRole("button", {
      name: "Stop simulation",
    });
    expect(buttonForB).toBeEnabled();

    // Run A resolves after switching to Run B: cache invalidation still targets Run A,
    // but stale snackbar / onStopRequested UI side effects are suppressed.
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

    // Also confirm stale onError from an earlier Run B request doesn't clobber Run C.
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
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(
      await screen.findByRole("button", { name: "Stop simulation" }),
    ).toBeEnabled();
  });
});
