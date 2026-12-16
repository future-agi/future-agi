import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
const { enqueueSnackbar } = await import("notistack");

vi.mock("src/api/harness/harness", () => ({
  cancelHarnessJob: vi.fn(() =>
    Promise.resolve({ status: { stage: "canceled" } }),
  ),
}));
const { cancelHarnessJob } = await import("src/api/harness/harness");
const { default: CancelBuildControl } = await import("../CancelBuildControl");

const renderControl = (props) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <CancelBuildControl {...props} />
    </QueryClientProvider>,
  );

beforeEach(() => {
  cancelHarnessJob.mockClear();
  enqueueSnackbar.mockClear();
});

describe("CancelBuildControl", () => {
  it("renders nothing when not in the building state", () => {
    const { container } = renderControl({ envId: "env-1", building: false });
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing without an env id", () => {
    const { container } = renderControl({ envId: undefined, building: true });
    expect(container).toBeEmptyDOMElement();
  });

  it("says Try again resumes an approved build, and a new build is needed otherwise", () => {
    const { unmount } = renderControl({
      envId: "env-1",
      building: true,
      resumable: true,
    });
    fireEvent.click(screen.getByRole("button", { name: /Cancel build/ }));
    expect(
      screen.getByText(/Try again picks it up in this environment/),
    ).toBeInTheDocument();
    unmount();

    renderControl({ envId: "env-1", building: true });
    fireEvent.click(screen.getByRole("button", { name: /Cancel build/ }));
    expect(screen.getByText(/You can start a new build/)).toBeInTheDocument();
  });

  it("confirms automatic-run preparation cancellation without promising a build retry", async () => {
    renderControl({ envId: "adapt-1", building: true, preparingRun: true });
    fireEvent.click(screen.getByRole("button", { name: "Cancel preparation" }));
    expect(screen.getByText("Stop preparing this run?")).toBeInTheDocument();
    expect(screen.getByText(/no scenarios will run/)).toBeInTheDocument();
    expect(cancelHarnessJob).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Stop preparation" }));
    await waitFor(() =>
      expect(cancelHarnessJob).toHaveBeenCalledWith("adapt-1", undefined),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Run preparation cancelled",
        { variant: "success" },
      ),
    );
  });

  it("confirms, then cancels the build through the mutation", async () => {
    renderControl({ envId: "env-1", building: true });

    // The bare button does not fire the cancel — a confirm gates it.
    fireEvent.click(screen.getByRole("button", { name: /Cancel build/ }));
    expect(cancelHarnessJob).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Stop build/ }));
    await waitFor(() =>
      expect(cancelHarnessJob).toHaveBeenCalledWith("env-1", undefined),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Build canceled", {
        variant: "success",
      }),
    );
  });
});
