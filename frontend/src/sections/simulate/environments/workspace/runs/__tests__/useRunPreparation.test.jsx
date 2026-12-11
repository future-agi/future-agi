import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook, act } from "@testing-library/react";
import useRunPreparation from "../useRunPreparation";

const navigate = vi.fn();
vi.mock("react-router-dom", async () => ({
  ...(await vi.importActual("react-router-dom")),
  useNavigate: () => navigate,
}));
const input = (state, result = {}, failure = null) => ({
  jobId: "adapt-1",
  job: {
    job: {
      metadata: { adaptation: { mode: "run" }, adaptation_result: result },
    },
    status: { state, stage: state, failure },
  },
});
const RUN = { run_test_id: "rt-1", test_execution_id: "te-1" };
beforeEach(() => navigate.mockReset());
afterEach(() => vi.useRealTimers());

describe("preparation inside Runs", () => {
  it("does nothing for a normal execution", () => {
    const { result } = renderHook(() => useRunPreparation(undefined));
    expect(result.current).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  });
  it("follows adaptation and waits for the execution before replacing its URL", () => {
    const view = renderHook((value) => useRunPreparation(value), {
      initialProps: input("running"),
    });
    expect(view.result.current.label).toBe("Adapting");
    expect(view.result.current.canCancel).toBe(true);
    view.rerender(input("completed", { composition_id: "env-1" }));
    expect(view.result.current.label).toBe("Starting");
    expect(view.result.current.canCancel).toBe(false);
    expect(navigate).not.toHaveBeenCalled();
    view.rerender(input("completed", { composition_id: "env-1", run: RUN }));
    expect(navigate).toHaveBeenCalledWith(
      "/dashboard/simulate/environments/env-1/runs/rt-1/te-1",
      { replace: true },
    );
  });
  it("resumes a bookmarked preparation whose execution already exists", () => {
    renderHook(() =>
      useRunPreparation(
        input("completed", { composition_id: "env-1", run: RUN }),
      ),
    );
    expect(navigate).toHaveBeenCalledTimes(1);
  });
  it("keeps checking the same job when dispatch takes more than thirty seconds", async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() =>
      useRunPreparation(input("completed", { composition_id: "env-1" })),
    );
    await act(() => vi.advanceTimersByTimeAsync(31000));
    expect(result.current.message).toContain("Still checking the original run");
    expect(navigate).not.toHaveBeenCalled();
  });
  it.each([
    ["failed", {}, { message: "sandbox lost" }, "sandbox lost"],
    [
      "completed",
      { compose: { message: "No matching tool" } },
      null,
      "No matching tool",
    ],
    [
      "completed",
      {
        composition_id: "env-1",
        run_failure: { message: "Credits exhausted" },
      },
      null,
      "Credits exhausted",
    ],
  ])(
    "retains a %s failure in the run page",
    (state, outcome, failure, message) => {
      const { result } = renderHook(() =>
        useRunPreparation(input(state, outcome, failure)),
      );
      expect(result.current.failure).toBe(message);
      expect(result.current.active).toBe(false);
      expect(navigate).not.toHaveBeenCalled();
    },
  );
  it("shows a confirmed cancellation rather than a failed run", () => {
    const { result } = renderHook(() => useRunPreparation(input("canceled")));
    expect(result.current.status).toBe("cancelled");
    expect(result.current.failure).toBeNull();
    expect(result.current.active).toBe(false);
  });
});
