import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { RunCostDetailApi } from "src/generated/api-contracts/api.schemas";
import * as epoch from "src/hooks/useEpochSocket";

const mockGet = vi.fn();
const mockPost = vi.fn();
const mockPut = vi.fn();

vi.mock("src/utils/axios", async (orig) => {
  const actual = await orig<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      get: (...args: unknown[]) => mockGet(...args),
      post: (...args: unknown[]) => mockPost(...args),
      put: (...args: unknown[]) => mockPut(...args),
    },
  };
});

import { getRunPlan, runPlanKey } from "../versions";
import { runHarnessEnvironment } from "../harnessEnvironments";
import { useResumeRun } from "../rerunScenarios";
import {
  formatCostQuantity,
  formatCostRate,
  useRunCostDetail,
} from "../runCost";
import {
  getSimulationRunPolicy,
  updateSimulationRunPolicy,
} from "../runPolicy";

describe("run budgets API helpers", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("passes trials > 1 to GET /run-plan/ and includes it in runPlanKey", async () => {
    mockGet.mockResolvedValueOnce({ data: { runnable: true, cost: null } });
    await getRunPlan("env-1", {}, ["k1"], null, null, 4);

    expect(mockGet).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      { params: { scenario_keys: "k1", trials: 4 } },
    );
    expect(runPlanKey("env-1", {}, ["k1"], null, null, 4)).not.toEqual(
      runPlanKey("env-1", {}, ["k1"], null, null, 1),
    );
  });

  it("sends max_credits in POST /run/ only when provided", async () => {
    mockPost.mockResolvedValue({ data: { job_id: "j1" } });
    await runHarnessEnvironment(
      "env-1",
      ["k1"],
      2,
      "key-1",
      {},
      null,
      null,
      null,
      500,
    );
    expect(mockPost).toHaveBeenLastCalledWith(
      "/simulate/api/harness-environments/env-1/run/",
      { scenario_ids: ["k1"], trials: 2, max_credits: 500 },
      { headers: { "Idempotency-Key": "key-1" } },
    );
  });

  it("sends max_credits in useResumeRun when raising the limit", async () => {
    mockPost.mockResolvedValueOnce({ data: { success_count: 1 } });
    const client = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }: { children: React.ReactNode }) =>
      React.createElement(QueryClientProvider, { client }, children);

    const { result } = renderHook(() => useResumeRun("exec-1"), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ maxCredits: 1500 });
    });

    expect(mockPost).toHaveBeenCalledWith(
      "/simulate/test-executions/exec-1/rerun-calls/",
      { rerun_type: "call_and_eval", unfinished_only: true, max_credits: 1500 },
    );
  });

  it("reads and updates GET/PUT /simulate/api/run-policy/", async () => {
    mockGet.mockResolvedValueOnce({
      data: {
        max_run_credits: 5000,
        updated_at: null,
        can_edit: true,
        billing_active: true,
      },
    });
    const policy = await getSimulationRunPolicy();
    expect(policy.max_run_credits).toBe(5000);
    expect(mockGet).toHaveBeenCalledWith("/simulate/api/run-policy/", {
      signal: undefined,
    });

    mockPut.mockResolvedValueOnce({
      data: {
        max_run_credits: null,
        updated_at: null,
        can_edit: true,
        billing_active: true,
      },
    });
    const cleared = await updateSimulationRunPolicy(null);
    expect(cleared.max_run_credits).toBeNull();
    expect(mockPut).toHaveBeenCalledWith("/simulate/api/run-policy/", {
      max_run_credits: null,
    });
  });

  it("formats quantities and per-unit rates cleanly", () => {
    expect(formatCostQuantity(1_063_600, "tokens")).toBe("1.06M tokens");
    expect(formatCostQuantity(12.5, "minutes")).toBe("12.5 min");
    expect(formatCostRate(0.0004, "tokens")).toBe("400 / 1M tokens");
    expect(formatCostRate(8, "minutes")).toBe("8 / min");
    expect(waitFor).toBeDefined();
  });

  it("writes sandbox compute in hours, never in minutes", () => {
    expect(formatCostQuantity(0.1234, "vcpu_hours")).toBe("0.12 vCPU-hours");
    expect(formatCostQuantity(1, "vcpu_hours")).toBe("1 vCPU-hour");
    expect(formatCostQuantity(0.0042, "gib_hours")).toBe("0.0042 GiB-hours");
    // By the number that is shown, not the one that was sent.
    expect(formatCostQuantity(1.001, "vcpu_hours")).toBe("1 vCPU-hour");
    expect(formatCostQuantity(2, "vcpu_hour")).toBe("2 vCPU-hours");
    expect(formatCostQuantity(48, "gib_hour")).toBe("48 GiB-hours");
    expect(formatCostRate(0.008, "gib_hour")).toBe("0.008 / GiB-hour");
    expect(formatCostRate(0.048, "vcpu_hours")).toBe("0.048 / vCPU-hour");
    expect(formatCostRate(0.012, "gib_hours")).toBe("0.012 / GiB-hour");
  });

  it("does not call a unit it does not know minutes", () => {
    expect(formatCostQuantity(3, "gpu_hours")).toBe("3 gpu hours");
    expect(formatCostRate(2, "gpu_hours")).toBe("2 / gpu hours");
  });

  it("reads a run's cost until it is final, with the live socket connected", async () => {
    const JOB = "0d4c7a9e-1b2f-4c3d-8e5f-6a7b8c9d0e1f";
    // RunCostDetailSerializer (simulate/serializers/harness_job.py). Usage
    // reported during a run sends no update, nor does an Epoch's check run.
    const cost = (
      state: NonNullable<RunCostDetailApi>["state"],
      credits: number,
    ): RunCostDetailApi => ({
      credits,
      basis: "list_rate",
      state,
      max_credits: null,
      limit_reached_at: null,
      stopped_by: null,
      not_started: 0,
      final_credits: state === "final" ? credits : null,
      cost_final_at: state === "final" ? "2026-12-20T10:05:00Z" : null,
      cost_adjusted_at: null,
      late_usage_credits: null,
      reason: null,
      by_action: [
        {
          action: "simulation",
          quantity: 1000,
          unit: "tokens",
          rate_credits: 0.0004,
          credits,
        },
        {
          action: "evaluations",
          quantity: null,
          unit: null,
          rate_credits: null,
          credits: 0,
        },
      ],
      not_in_total: [
        { item: "not_started", count: 0 },
        { item: "platform_failure", count: 0 },
      ],
      uncounted: ["error_localizer", "eval_only_reruns"],
    });
    // The two parts of the job this read uses.
    const job = (detail: RunCostDetailApi) => ({
      data: { job: { job_id: JOB }, cost: detail },
    });
    vi.useFakeTimers();
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    try {
      mockGet
        .mockResolvedValueOnce(job(cost("running", 0.2)))
        .mockResolvedValueOnce(job(cost("provisional", 0.4)))
        .mockResolvedValue(job(cost("final", 0.4)));
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const { result, unmount } = renderHook(
        () => useRunCostDetail("exec-1", { harnessJobId: JOB }),
        {
          wrapper: ({ children }: { children: React.ReactNode }) =>
            React.createElement(QueryClientProvider, { client }, children),
        },
      );
      await act(() => vi.advanceTimersByTimeAsync(100));
      expect(result.current.data?.credits).toBe(0.2);

      await act(() => vi.advanceTimersByTimeAsync(5000));
      expect(result.current.data?.state).toBe("provisional");

      await act(() => vi.advanceTimersByTimeAsync(5000));
      expect(result.current.data?.state).toBe("final");
      await act(() => vi.advanceTimersByTimeAsync(30_000));
      expect(mockGet).toHaveBeenCalledTimes(3);
      unmount();
    } finally {
      socket.mockRestore();
      vi.useRealTimers();
    }
  });
});
