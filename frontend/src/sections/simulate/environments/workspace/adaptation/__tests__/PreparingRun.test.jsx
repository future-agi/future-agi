import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, act, fireEvent } from "src/utils/test-utils";
import PreparingRun from "../PreparingRun";

const navigate = vi.fn();
vi.mock("react-router-dom", async () => ({
  ...(await vi.importActual("react-router-dom")),
  useNavigate: () => navigate,
}));
vi.mock("../../../buildEnvironment/building/CancelBuildControl", () => ({
  default: () => null,
}));

const jobOf = (state, result = {}, failure = null) => ({
  job: {
    metadata: {
      name: "Internal knowledge · Shadow",
      adaptation: { mode: "run" },
      adaptation_result: result,
    },
  },
  status: { state, stage: state, failure },
});
const RUN = { run_test_id: "rt-1", test_execution_id: "te-1" };
const onRefresh = vi.fn();
const page = (job, error) => (
  <PreparingRun jobId="adapt-1" job={job} error={error} onRefresh={onRefresh} />
);
beforeEach(() => {
  navigate.mockReset();
  onRefresh.mockReset();
});
afterEach(() => vi.useRealTimers());

describe("automatic run preparation", () => {
  it("shows the actual preparation step without asking for approval", () => {
    const view = render(page(jobOf("provisioning")));
    expect(screen.getByText("Reading your agent")).toHaveAttribute(
      "aria-current",
      "step",
    );
    view.rerender(page(jobOf("running")));
    expect(
      screen.getByText("Mapping arguments and checking them on every case"),
    ).toHaveAttribute("aria-current", "step");
    expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  });

  it("stays on preparation after sealing, then replaces it with the execution page", () => {
    const view = render(page(jobOf("completed", { composition_id: "env-1" })));
    expect(screen.getByText("Starting the run")).toHaveAttribute(
      "aria-current",
      "step",
    );
    expect(navigate).not.toHaveBeenCalled();
    view.rerender(
      page(jobOf("completed", { composition_id: "env-1", run: RUN })),
    );
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-1/runs/rt-1/te-1",
      { replace: true },
    );
  });

  it("resumes a direct link whose run already started", () => {
    render(page(jobOf("completed", { composition_id: "env-1", run: RUN })));
    expect(navigate).toHaveBeenCalledTimes(1);
  });

  it("keeps waiting for the same run after thirty seconds", async () => {
    vi.useFakeTimers();
    render(page(jobOf("completed", { composition_id: "env-1" })));
    await act(() => vi.advanceTimersByTimeAsync(31000));
    expect(screen.getByText(/Still checking the original run/)).toBeVisible();
    expect(navigate).not.toHaveBeenCalled();
  });

  it.each([
    ["failed", {}, { message: "the sandbox was lost" }, "the sandbox was lost"],
    [
      "completed",
      { compose: { message: "the agent reaches no environment tool" } },
      null,
      "the agent reaches no environment tool",
    ],
    [
      "completed",
      {
        composition_id: "env-1",
        run_failure: {
          code: "usage_limit_reached",
          message: "you have used all your simulation calls",
        },
      },
      null,
      "you have used all your simulation calls",
    ],
  ])(
    "keeps a %s outcome and its reason on the page",
    (state, result, failure, message) => {
      render(page(jobOf(state, result, failure)));
      expect(screen.getByText(message)).toBeVisible();
      expect(
        screen.queryByRole("status", { name: "Preparing your run" }),
      ).toBeNull();
      expect(navigate).not.toHaveBeenCalled();
      if (result.composition_id) {
        fireEvent.click(
          screen.getByRole("button", { name: "Open environment" }),
        );
        expect(navigate).toHaveBeenCalledWith(
          "/dashboard/simulate/environments/env-1",
        );
      }
    },
  );

  it("shows cancellation without treating it as a failure", () => {
    render(page(jobOf("canceled")));
    expect(screen.getByText(/Run preparation was cancelled/)).toBeVisible();
    expect(screen.queryByText("Run preparation failed")).toBeNull();
  });

  it("retries a failed status read without creating another run", () => {
    render(page(jobOf("running"), { message: "gateway timeout" }));
    expect(screen.getByText("gateway timeout")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(navigate).not.toHaveBeenCalled();
  });
});
