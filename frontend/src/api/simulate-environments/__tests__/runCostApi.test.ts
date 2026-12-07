import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";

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
  formatRunCreditsRange,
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
    expect(mockGet).toHaveBeenCalledWith("/simulate/api/run-policy/");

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

  it("formats ranges, quantities, and per-unit rates cleanly", () => {
    expect(formatRunCreditsRange(120, 240)).toBe("≈ 120–240 credits");
    expect(formatRunCreditsRange(120, 120)).toBe("≈ 120 credits");
    expect(formatCostQuantity(1_063_600, "tokens")).toBe("1.06M tokens");
    expect(formatCostQuantity(12.5, "minutes")).toBe("12.5 min");
    expect(formatCostRate(0.0004, "tokens")).toBe("400 / 1M tokens");
    expect(formatCostRate(8, "minutes")).toBe("8 / min");
    expect(waitFor).toBeDefined();
  });
});
