import { act, renderHook, waitFor } from "@testing-library/react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { resetEnvironmentsStore } from "src/sections/simulate/environments/store/useEnvironmentsStore";
import { jobToBuildProgress } from "src/sections/simulate/environments/buildEnvironment/buildPipeline.constants";

vi.mock("src/api/harness/harness", () => ({ getHarnessJob: vi.fn() }));
const { getHarnessJob } = await import("src/api/harness/harness");
const { STEP_MS, useBuildProgress } = await import(
  "src/sections/simulate/environments/buildEnvironment/buildProgress"
);

const jobAt = (stage, statusExtra = {}) => ({
  status: { stage, ...statusExtra },
  events: [],
  stage_outputs: [],
});

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

// ---- The pure mapping (the important logic) --------------------------------
describe("jobToBuildProgress", () => {
  it("credits nothing while still understanding the agent", () => {
    expect(jobToBuildProgress(jobAt("understanding_agent"))).toEqual({
      done: [],
      running: true,
      failure: null,
    });
  });

  it("accrues milestones as the stage advances", () => {
    expect(jobToBuildProgress(jobAt("generating_scenarios")).done).toEqual([
      "understand",
      "build",
    ]);
  });

  it("marks every milestone done and running false at completed", () => {
    expect(jobToBuildProgress(jobAt("completed"))).toEqual({
      done: ["understand", "build", "scenarios"],
      running: false,
      failure: null,
    });
  });

  it("puts a folder that can't be read on the first step, with no retry", () => {
    const out = jobToBuildProgress(
      jobAt("failed", {
        failure: {
          stage: "acquiring_source",
          code: "subfolder_not_found",
          message: "The folder 'agents/support' is not in this repository",
          domain: "agent",
        },
      }),
    );
    expect(out.failure.stepId).toBe("understand");
    expect(out.failure.detail).toBe(
      "The folder 'agents/support' is not in this repository",
    );
    expect(out.failure.retryable).toBe(false);
  });

  it("maps a failure stage to its exact pipeline step", () => {
    const out = jobToBuildProgress(
      jobAt("failed", {
        failure: {
          stage: "building_environment",
          message: "boom",
          person_message: "Server wording for this failed build.",
          domain: "infrastructure",
        },
      }),
    );
    expect(out.running).toBe(false);
    expect(out.done).toEqual(["understand"]);
    expect(out.failure).toMatchObject({
      stepId: "build-env",
      retryable: true,
    });
    expect(out.failure.detail).toBe("Server wording for this failed build.");
  });

  it("reads a failure the platform set as final as recorded, never as a retry", () => {
    // The platform writes these with retryable false: the same build would fail the same way.
    const out = jobToBuildProgress(
      jobAt("failed", {
        failure: {
          stage: "understanding_agent",
          domain: "infrastructure",
          code: "subfolder_ignored",
          retryable: false,
          message:
            "the build asked for folder 'agents/support' but the harness read the repository root",
        },
      }),
    );
    expect(out.failure.detail).toBe(
      "the build asked for folder 'agents/support' but the harness read the repository root",
    );
    expect(out.failure.retryable).toBe(false);
  });

  it("honors explicit retryable: true even when domain is not infrastructure", () => {
    const out = jobToBuildProgress(
      jobAt("failed", {
        failure: {
          stage: "building_environment",
          domain: "environment",
          retryable: true,
          message: "Temporary upstream failure.",
        },
      }),
    );
    expect(out.failure.retryable).toBe(true);
  });

  it("leaves a failure with no cause outside our infrastructure as recorded", () => {
    const out = jobToBuildProgress(
      jobAt("failed", {
        failure: {
          stage: "building_environment",
          domain: "environment",
          code: "provider_credentials_invalid",
          message: "The Vapi key was rejected.",
        },
      }),
    );
    expect(out.failure.detail).toBe("The Vapi key was rejected.");
  });

  it("marks a canceled build terminal (freezes the animation) without failing a step", () => {
    const out = jobToBuildProgress(jobAt("canceled"));
    expect(out.running).toBe(false);
    // A cancel is terminal, so it carries a failure marker — that is what stops
    // DerivingAnimation. But no specific step failed, so stepId is null and the
    // pipeline just stops where it was rather than showing a red step.
    expect(out.failure).toMatchObject({ canceled: true, retryable: false });
    expect(out.failure.stepId).toBeNull();
  });

  it("returns an empty slice for a job with no status", () => {
    expect(jobToBuildProgress(undefined)).toEqual({
      done: [],
      running: false,
      failure: null,
    });
  });
});

// ---- Real poll path --------------------------------------------------------
describe("useBuildProgress — real poll", () => {
  beforeEach(() => {
    resetEnvironmentsStore();
    getHarnessJob.mockReset();
  });

  it("derives the slice from the live job and narrates milestones", async () => {
    getHarnessJob.mockResolvedValue(jobAt("completed"));
    const { result } = renderHook(
      () =>
        useBuildProgress({
          envId: "job-1",
          agentRef: "acme/bot@main",
          enabled: true,
        }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() =>
      expect(result.current.done).toEqual(["understand", "build", "scenarios"]),
    );
    expect(result.current.running).toBe(false);
    await waitFor(() => expect(result.current.turns.length).toBeGreaterThan(0));
  });

  it("does not fetch while disabled", () => {
    getHarnessJob.mockResolvedValue(jobAt("completed"));
    const { result } = renderHook(
      () =>
        useBuildProgress({
          envId: "job-1",
          agentRef: "acme/bot@main",
          enabled: false,
        }),
      { wrapper: makeWrapper() },
    );
    expect(getHarnessJob).not.toHaveBeenCalled();
    expect(result.current.done).toEqual([]);
  });

  it("answers a console ask with a fixture reply (no build API)", () => {
    const { result } = renderHook(
      () =>
        useBuildProgress({
          envId: "job-1",
          agentRef: "acme/bot@main",
          enabled: false,
        }),
      { wrapper: makeWrapper() },
    );
    act(() => result.current.send("what did you seed?"));
    const [userTurn, builderTurn] = result.current.turns;
    expect(userTurn).toMatchObject({
      role: "user",
      text: "what did you seed?",
    });
    expect(builderTurn.steps[0]).toMatchObject({
      kind: "json",
      label: "seeded",
    });
  });
});

// ---- Mock timer walk (mockMode: a draft that could not be built for real) --
describe("useBuildProgress — mockMode timer walk", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    resetEnvironmentsStore();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("walks the fixture stages to completion", () => {
    const { result } = renderHook(
      () =>
        useBuildProgress({
          envId: "env-1",
          agentRef: "acme/support-bot@main",
          enabled: true,
          mockMode: true,
        }),
      { wrapper: makeWrapper() },
    );
    act(() => vi.advanceTimersByTime(20000));
    expect(result.current.done).toEqual(["understand", "build", "scenarios"]);
    expect(result.current.running).toBe(false);
    expect(getHarnessJob).not.toHaveBeenCalled();
  });

  it("resets the walk when enabled flips back to false mid-run", () => {
    const { result, rerender } = renderHook(
      ({ enabled }) =>
        useBuildProgress({
          envId: "env-1",
          agentRef: "acme/support-bot@main",
          enabled,
          mockMode: true,
        }),
      { wrapper: makeWrapper(), initialProps: { enabled: true } },
    );
    act(() => vi.advanceTimersByTime(STEP_MS * 3));
    expect(result.current.turns).toHaveLength(1);

    // The walk's own state resets: timers cleared, reducer reset.
    rerender({ enabled: false });
    expect(result.current.turns).toEqual([]);
    expect(result.current.running).toBe(false);
  });
});
