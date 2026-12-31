import React from "react";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const calls = vi.hoisted(() => ({ snack: [], api: [] }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (text, opts) => calls.snack.push([text, opts?.variant]),
  closeSnackbar: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/experiment-run-actions", () => {
  const ok =
    (name, result) =>
    (...args) => {
      calls.api.push([name, ...args]);
      return Promise.resolve({
        data: { status: true, result: calls.answer ?? result },
      });
    };
  return {
    stopRuns: ok("stop", {
      runs: [{ run_id: "RUN_9B", name: "Prompt", status: "STOPPING" }],
    }),
    resumeRuns: ok("resume", { runs: [{ pending: 36 }] }),
    rerunCells: ok("rerunCells", {}),
    rerunExperiments: ok("rerun", "Re-Run has started for the experiments."),
    uploadRunResults: ok("upload", { accepted: 20 }),
  };
});

vi.mock("src/api/develop/runs", async (original) => ({
  ...(await original()),
  fetchExperimentDetail: async () => ({
    data: {
      status: true,
      result: {
        runs: [
          {
            ...run,
            status:
              calls.api.at(-1)?.[0] === "resume" ? "running" : "cancelled",
          },
        ],
        runs_total: 1,
        runs_has_more: false,
      },
    },
  }),
}));

import useRunActions from "../useRunActions";
import { useRunActionConfirmStore } from "src/sections/develop-detail/Experiment/runActionConfirm";

const run = {
  run_id: "RUN_9B",
  label: "#9B",
  experiment_id: "EXP_9",
  // The server names the experiment; it sends no number of it.
  experiment_name: "Two endpoints",
  progress: { done: 12, total: 48, errors: 2 },
};
const WAITS =
  "This experiment is still running. The rerun starts when it finishes.";
const wrapper = ({ children }) => (
  <QueryClientProvider client={new QueryClient()}>
    {children}
  </QueryClientProvider>
);

describe("useRunActions", () => {
  beforeEach(() => {
    calls.snack.length = 0;
    calls.api.length = 0;
    calls.answer = null;
    useRunActionConfirmStore.setState({ hosts: [], request: null });
  });

  it("stops one run and says how many examples are kept", async () => {
    const { result } = renderHook(() => useRunActions(run), { wrapper });
    await act(() => result.current.stop());
    expect(calls.api[0]).toEqual(["stop", "EXP_9", ["RUN_9B"]]);
    expect(calls.snack).toEqual([
      [
        "Stop requested for #9B. Waiting for stopped state and kept-row count.",
        "info",
      ],
      ["Stopped #9B · 12 of 48 rows kept", "success"],
    ]);
    expect(result.current.labels.resume).toBe("Resume · 36 left");
  });

  it("asks before stopping when a confirm host is mounted", async () => {
    useRunActionConfirmStore.setState({ hosts: [1], request: null });
    const { result } = renderHook(() => useRunActions(run), { wrapper });
    let pending;
    act(() => {
      pending = result.current.stop();
    });
    const req = useRunActionConfirmStore.getState().request;
    expect(req.title).toBe("Stop #9B?");
    expect(req.content).toMatch(/So far about 12 of 48 rows are done/);
    await act(async () => {
      req.resolve(false);
      await pending;
    });
    expect(calls.api).toEqual([]);
  });

  it("re-runs the experiment (re-run/) or only this run (rerun-cells)", async () => {
    const { result } = renderHook(() => useRunActions(run), { wrapper });
    await act(() => result.current.rerunAll());
    await act(() => result.current.rerunRun());
    expect(calls.api[0]).toEqual(["rerun", ["EXP_9"]]);
    expect(calls.api[1]).toEqual([
      "rerunCells",
      "EXP_9",
      { source_ids: ["RUN_9B"] },
    ]);
    expect(calls.snack.map((s) => s[0])).toEqual([
      "Re-running “Two endpoints”",
      "Re-running #9B on 48 examples",
    ]);
  });

  it("says that an accepted rerun waits for the run that is going", async () => {
    calls.answer = {
      message: WAITS,
      workflow_id: "rerun-experiment-cells-EXP_9-after-0123",
    };
    const { result } = renderHook(() => useRunActions(run), { wrapper });
    await act(() => result.current.rerunRun());
    await act(() => result.current.rerunFailed());
    await act(() => result.current.rescore(["UEM_1"]));
    expect(calls.snack.map((s) => s[0])).toEqual([WAITS, WAITS, WAITS]);
  });

  it("resumes, retries failed rows, re-scores and simulates no upload", async () => {
    const { result } = renderHook(() => useRunActions(run), { wrapper });
    await act(() => result.current.resume());
    await act(() => result.current.rerunFailed());
    await act(() => result.current.rescore(["UEM_1"]));
    // It marked a customer's waiting run complete with no results.
    expect(result.current).not.toHaveProperty("simulateUpload");
    expect(calls.api.map((c) => c[0])).toEqual([
      "resume",
      "rerunCells",
      "rerunCells",
    ]);
    expect(calls.api[1][2]).toEqual({
      source_ids: ["RUN_9B"],
      failed_only: true,
    });
    expect(calls.api[2][2]).toEqual({ user_eval_metric_ids: ["UEM_1"] });
    expect(calls.snack.map((s) => s[0])).toEqual([
      "#9B resumed · 36 rows left",
      "Retrying 2 failed examples of #9B",
      "Re-scoring #9B",
    ]);
  });
});
