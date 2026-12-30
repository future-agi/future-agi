import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  BUILD_STATUS,
  ENV_STATUS,
  PARKED_REFETCH_MS,
} from "src/api/simulate-environments/environmentStatus";
import { environmentName } from "src/api/simulate-environments/harnessJob";
import { resetUserStore } from "src/utils/auth/userStoreResets";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/api/harness/harness", () => ({ getHarnessJob: vi.fn() }));
vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  getHarnessEnvironment: vi.fn(),
}));

const { getHarnessJob } = await import("src/api/harness/harness");
const { getHarnessEnvironment } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);
const {
  useEnvironment,
  isVersioningPending,
  harnessJobToEnvironment,
  stageOutputsToWorld,
  harnessEnvState,
  canRunHeader,
  harnessJobQuery,
  harnessEnvironmentQuery,
  jobRefetchInterval,
  SAVE_GRACE_MS,
} = await import("../environment");
const { MOCK_WORLD } = await import("../_fixtures/world");

// A completed harness job detail. `platform` sits at the TOP LEVEL, sibling of
// `job`/`status`/`stage_outputs` — `status` deliberately carries no platform, so
// a mapping that read `status.platform` would surface undefined and fail.
const COMPLETED_JOB = {
  job: {
    job_id: "job-done",
    metadata: { name: "Done Environment" },
    scenario_count: 5,
    agent: { connector: "livekit" },
  },
  status: { stage: "completed", updated_at: "2026-09-15T09:00:00Z" },
  credentials: { detected_connectors: ["livekit"] },
  platform: { run_test_id: "rt1", test_execution_id: "ex1" },
  stage_outputs: [
    {
      id: "o1",
      kind: "contract",
      data: {
        one_liner: "A returns-and-orders phone line.",
        modality: "voice",
        tools: [{ name: "lookup_order" }, { name: "issue_refund" }],
        hard_constraints: ["Verify identity before changing an account."],
      },
    },
    {
      id: "o2",
      kind: "environment",
      data: { services: ["postgres", "redis"] },
    },
  ],
};

// A job whose calls are running: "running" is stage 10 of 14, past
// connecting_agent, so the environment itself is already built.
const RUNNING_JOB = {
  job: {
    job_id: "job-run",
    metadata: { name: "Running Environment" },
    scenario_count: 5,
    agent: { connector: "livekit" },
  },
  status: { stage: "running", updated_at: "2026-09-15T09:00:00Z" },
  credentials: { detected_connectors: ["livekit"] },
  stage_outputs: [],
};

// A job still assembling its world — the stage the build experience renders on.
const BUILDING_JOB = {
  ...RUNNING_JOB,
  job: {
    ...RUNNING_JOB.job,
    job_id: "job-building",
    metadata: { name: "Building Environment" },
  },
  status: {
    stage: "generating_environment",
    updated_at: "2026-09-15T09:00:00Z",
  },
};

// A completed job that also carries top-level registered scenarios, to exercise
// the job.scenarios[] fallback in harnessEnvState.
const JOB_WITH_SCENARIOS = {
  job: {
    job_id: "job-sc",
    metadata: { name: "Scenario Env" },
    scenario_count: 9,
  },
  status: { stage: "completed", updated_at: "2026-09-15T09:00:00Z" },
  credentials: { detected_connectors: ["vapi"] },
  scenarios: [
    {
      scenario_key: "sk1",
      name: "sc_one",
      instruction: "Track a delivery",
      use_case: "UC1",
    },
    {
      scenario_key: "sk2",
      name: "sc_two",
      instruction: "Dispute a charge",
      use_case: "UC2",
    },
  ],
  stage_outputs: [],
};

const notFoundError = () => {
  // The axios interceptor rejects with statusCode (not response.status).
  const err = new Error("job not found");
  err.statusCode = 404;
  return err;
};

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { queryClient, Wrapper };
};
beforeEach(() => {
  getHarnessJob.mockReset();
  getHarnessEnvironment.mockReset();
  getHarnessEnvironment.mockResolvedValue(null);
});

describe("useEnvironment resolution order", () => {
  it("returns the client env it is given without fetching", async () => {
    const clientEnv = { id: "env-1", name: "My Build" };
    const { Wrapper } = makeWrapper();

    const { result } = renderHook(
      () => useEnvironment("env-1", { clientEnv }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(result.current.source).toBe("client"));
    expect(result.current.env.id).toBe("env-1");
    expect(getHarnessJob).not.toHaveBeenCalled();
  });

  it("fetches the harness job on a store miss and maps name/status", async () => {
    getHarnessJob.mockResolvedValue(RUNNING_JOB);
    const { Wrapper } = makeWrapper();

    const { result } = renderHook(() => useEnvironment("job-run"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.source).toBe("harness"));
    expect(getHarnessJob).toHaveBeenCalledTimes(1);
    expect(result.current.env.name).toBe(environmentName(RUNNING_JOB.job));
    expect(result.current.env.status).toBe(ENV_STATUS.RUNNING);
  });

  it("reads platform ids from the top-level item.platform", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const { Wrapper } = makeWrapper();

    const { result } = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.source).toBe("harness"));
    expect(result.current.env.platform.runTestId).toBe("rt1");
    expect(result.current.env.platform.testExecutionId).toBe("ex1");
  });

  it("polls while non-terminal and stops once completed", async () => {
    const { queryClient, Wrapper } = makeWrapper();

    getHarnessJob.mockResolvedValue(RUNNING_JOB);
    const running = renderHook(() => useEnvironment("job-run"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(running.result.current.source).toBe("harness"));
    const runningQuery = queryClient
      .getQueryCache()
      .find({ queryKey: ["harness-job", "job-run"] });
    expect(runningQuery.options.refetchInterval(runningQuery)).toBeTruthy();

    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const done = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(done.result.current.source).toBe("harness"));
    const doneQuery = queryClient
      .getQueryCache()
      .find({ queryKey: ["harness-job", "job-done"] });
    expect(doneQuery.options.refetchInterval(doneQuery)).toBe(false);
  });

  it("polls a build waiting for capacity with the live socket connected, and leaves the rest to updates", async () => {
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    try {
      const { queryClient, Wrapper } = makeWrapper();
      // CapacityQueueSerializer (simulate/serializers/harness_job.py).
      const waiting = {
        ...BUILDING_JOB,
        status: {
          ...BUILDING_JOB.status,
          state: "waiting_for_capacity",
          stage: "waiting_for_capacity",
          capacity_queue: {
            state: "waiting_for_capacity",
            position: 3,
            reason: "org_capacity",
            queued_at: "2026-09-15T08:59:00Z",
            max_wait_seconds: 900,
            wait_exceeded: false,
          },
        },
      };
      getHarnessJob.mockResolvedValue(waiting);
      const { result, unmount } = renderHook(
        () => useEnvironment("job-building"),
        { wrapper: Wrapper },
      );
      await waitFor(() => expect(result.current.source).toBe("harness"));
      const queryKey = ["harness-job", "job-building"];
      const query = queryClient.getQueryCache().find({ queryKey });
      // Other jobs' updates move its place in the queue and never name it.
      expect(query.options.refetchInterval(query)).toBe(5000);

      queryClient.setQueryData(queryKey, BUILDING_JOB);
      expect(query.options.refetchInterval(query)).toBe(false);
      unmount();
    } finally {
      socket.mockRestore();
    }
  });

  it("takes world tools from the contract output, and carries none without one", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const { Wrapper } = makeWrapper();
    const parsed = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(parsed.result.current.source).toBe("harness"));
    expect(parsed.result.current.env.tools.map((t) => t.name)).toEqual([
      "lookup_order",
      "issue_refund",
    ]);

    // RUNNING_JOB carries no parseable stage output. A real environment must not
    // be filled in from the "Customer Support Line" fixture world.
    getHarnessJob.mockResolvedValue(RUNNING_JOB);
    const unparseable = renderHook(() => useEnvironment("job-run"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(unparseable.result.current.source).toBe("harness"),
    );
    const env = unparseable.result.current.env;
    expect(env.tools).toBeUndefined();
    expect(env.rules).toBeUndefined();
    expect(env.seed).toBeUndefined();
    expect(env.description).toBeUndefined();
    expect(env.name).not.toBe(MOCK_WORLD.name);
  });

  it("bootstraps an endpoint agent and no scenarios until the run emits them", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.bootstrapState).toBeDefined());
    expect(result.current.bootstrapState.agent.via).toBe("endpoint");
    // COMPLETED_JOB declares scenario_count but emits no scenarios output and
    // registers none; the derived fixture pool must not stand in for scenarios
    // the run never made.
    expect(result.current.bootstrapState.scenarios).toEqual([]);
  });

  it("enables canRunHeader only when a completed harness has real scenarios", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.source).toBe("harness"));
    expect(canRunHeader("harness", result.current.env, true)).toBe(true);
    expect(canRunHeader("harness", result.current.env, false)).toBe(false);
  });

  it("flags an unknown id as notFound on a 404", async () => {
    getHarnessJob.mockRejectedValue(notFoundError());
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("nope"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.notFound).toBe(true));
    expect(result.current.env).toBeNull();
  });

  it("resolves a prebuilt template without a job or environment request", async () => {
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("env-voice-support"), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.source).toBe("template"));
    expect(result.current.env.id).toBe("env-voice-support");
    expect(getHarnessJob).not.toHaveBeenCalled();
    expect(getHarnessEnvironment).not.toHaveBeenCalled();
  });
});

describe("stageOutputsToWorld", () => {
  it("parses a contract output into world fields", () => {
    const world = stageOutputsToWorld(COMPLETED_JOB.stage_outputs);
    expect(world.tools.map((t) => t.name)).toEqual([
      "lookup_order",
      "issue_refund",
    ]);
    expect(world.rules).toEqual([
      "Verify identity before changing an account.",
    ]);
    // environment.services surface; the output carries no seed tables.
    expect(world.seed.services).toEqual(["postgres", "redis"]);
    expect(world.seed.tables).toEqual([]);
  });

  it("returns null when nothing is parseable", () => {
    expect(stageOutputsToWorld([])).toBeNull();
    expect(stageOutputsToWorld([{ kind: "runs", data: {} }])).toBeNull();
  });

  it("maps scenario output rows into table-ready scenarios", () => {
    const outputs = [
      {
        kind: "scenarios",
        data: [
          {
            name: "happy_path",
            instruction: "Answer a delivery query.",
            use_case: "Track a delivery",
          },
        ],
      },
    ];
    const state = harnessEnvState(
      { job: { job_id: "j", scenario_count: 1 }, status: {} },
      stageOutputsToWorld(outputs),
    );
    expect(state.scenarios[0]).toMatchObject({
      id: "happy_path",
      name: "happy_path",
      task: "Answer a delivery query.",
      useCase: "Track a delivery",
    });
  });

  it("falls back to the job's registered scenarios when outputs carry none", () => {
    const { world } = harnessJobToEnvironment(JOB_WITH_SCENARIOS);
    const state = harnessEnvState(JOB_WITH_SCENARIOS, world);
    // Neither stage_outputs scenarios nor a fixture pool — the two registered
    // scenarios win.
    expect(state.scenarios.map((s) => s.id)).toEqual(["sk1", "sk2"]);
  });
});

describe("harnessJobToEnvironment — only the real world, no fixture fill", () => {
  it("surfaces parsed world fields and carries the real seed verbatim", () => {
    const { env } = harnessJobToEnvironment(COMPLETED_JOB);
    expect(env.tools.map((t) => t.name)).toEqual([
      "lookup_order",
      "issue_refund",
    ]);
    expect(env.seed.services).toEqual(["postgres", "redis"]);
    // The run emitted no seed tables, so none are shown — the "Customer Support
    // Line" fixture tables must not fill the gap.
    expect(env.seed.tables).toEqual([]);
    // No provenance is produced: without the overlay every present field is real,
    // and an absent one renders its own empty state rather than a Sample badge.
    expect(env.provenance).toBeUndefined();
  });

  it("leaves every world field absent when the run parses nothing", () => {
    const { env } = harnessJobToEnvironment(RUNNING_JOB);
    expect(env.tools).toBeUndefined();
    expect(env.rules).toBeUndefined();
    expect(env.seed).toBeUndefined();
    expect(env.description).toBeUndefined();
    expect(env.evalPreset).toBeUndefined();
    expect(env.name).not.toBe(MOCK_WORLD.name);
  });
});

describe("harnessJobToEnvironment", () => {
  it("does not expose environment versioning on a design job until an agent is connected", () => {
    const design = {
      ...COMPLETED_JOB,
      job: {
        ...COMPLETED_JOB.job,
        metadata: {
          ...COMPLETED_JOB.job.metadata,
          design: { name: "Designed environment" },
        },
      },
      versioning: { enabled: true, nudges_enabled: true },
    };

    expect(harnessJobToEnvironment(design).env.supportsEvidenceImports).toBe(
      false,
    );
    expect(
      harnessJobToEnvironment(COMPLETED_JOB).env.supportsEvidenceImports,
    ).toBe(true);
    expect(harnessJobToEnvironment(design).env.versioning).toEqual({
      enabled: false,
      nudges_enabled: true,
      untilAgent: true,
    });

    design.job.metadata.release_composition = { suite: { id: "suite-1" } };
    const { env: connected } = harnessJobToEnvironment(design);
    expect(connected.versioning).toEqual({
      enabled: true,
      nudges_enabled: true,
    });
    expect(connected.supportsEvidenceImports).toBe(true);
  });

  it("reads platform from the top-level detail response", () => {
    const { env } = harnessJobToEnvironment(COMPLETED_JOB);
    expect(env.platform.runTestId).toBe("rt1");
    expect(env.platform.testExecutionId).toBe("ex1");
    expect(env.status).toBe(ENV_STATUS.READY);
  });

  it("exposes buildProgress as { done, total } so the building banner can count", () => {
    const { env } = harnessJobToEnvironment(BUILDING_JOB);
    expect(env.buildStatus).toBe("building");
    expect(env.buildProgress).toEqual({
      done: expect.any(Number),
      total: expect.any(Number),
    });
    expect(env.buildProgress.total).toBeGreaterThan(0);
  });

  it("reads a job as Reading only while its design review reads the agent", () => {
    const at = (metadata) =>
      harnessJobToEnvironment({
        ...BUILDING_JOB,
        job: { ...BUILDING_JOB.job, metadata },
        status: { ...BUILDING_JOB.status, stage: "understanding_agent" },
      }).env.status;
    expect(at({ design_review: { status: "reading" } })).toBe(
      ENV_STATUS.READING,
    );
    expect(at({ name: "Building Environment" })).toBe(ENV_STATUS.BUILDING);
  });

  it("reads a running job as still building, through the release checks", () => {
    expect(harnessJobToEnvironment(RUNNING_JOB).env.buildStatus).toBe(
      "building",
    );
  });

  it("marks a terminal-failed job as failed (not building) and carries the failure", () => {
    const failed = {
      ...RUNNING_JOB,
      status: {
        stage: "failed",
        updated_at: "2026-09-21T14:02:13Z",
        failure: {
          domain: "infrastructure",
          stage: "queued",
          code: "sandbox_launch_failed",
          message: "boom",
        },
      },
    };
    const { env } = harnessJobToEnvironment(failed);
    expect(env.buildStatus).toBe("failed");
    expect(env.status).toBe(ENV_STATUS.FAILED);
    expect(env.buildError).toMatchObject({
      code: "sandbox_launch_failed",
      message: "boom",
    });
  });

  it("marks a canceled job as failed too", () => {
    const canceled = {
      ...RUNNING_JOB,
      status: { stage: "canceled", updated_at: "2026-09-21T14:02:13Z" },
    };
    expect(harnessJobToEnvironment(canceled).env.buildStatus).toBe("failed");
  });
});

describe("canRunHeader", () => {
  it("requires both a persisted RunTest and real runnable scenarios", () => {
    const completed = { status: "ready", platform: { runTestId: "rt1" } };
    expect(canRunHeader("harness", completed, true)).toBe(true);
    expect(canRunHeader("harness", completed, false)).toBe(false);
    expect(
      canRunHeader("harness", { status: "ready", platform: {} }, true),
    ).toBe(false);
    expect(
      canRunHeader("harness", { ...completed, status: "finalizing" }, true),
    ).toBe(false);
  });

  it("falls back to canRun for non-harness sources", () => {
    expect(canRunHeader("client", {}, true)).toBe(true);
    expect(
      canRunHeader("client", { platform: { runTestId: "rt1" } }, false),
    ).toBe(false);
  });
});

describe("useEnvironment status when the detail is older than the job poll", () => {
  const DETAIL_FROM_VALIDATION = {
    id: "job-fin",
    overview: {
      id: "job-fin",
      name: "Finalizing Environment",
      agent_type: "voice",
      status: "building",
      stage: "validating_scenarios",
    },
    contract: { one_liner: "A returns-and-orders phone line." },
  };
  const jobInCleanup = (status) => ({
    ...RUNNING_JOB,
    job: { ...RUNNING_JOB.job, job_id: "job-fin" },
    status: {
      stage: "cleaning_up",
      updated_at: "2026-09-15T09:05:00Z",
      ...status,
    },
    platform: { run_test_id: "rt1", test_execution_id: "ex1" },
  });

  const renderEnv = async (job) => {
    getHarnessJob.mockResolvedValue(job);
    getHarnessEnvironment.mockResolvedValue(DETAIL_FROM_VALIDATION);
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("job-fin"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(result.current.env?.description).toBe(
        "A returns-and-orders phone line.",
      ),
    );
    return result.current.env;
  };

  it("shows Finalizing from the job poll, not the detail's stale Building, and keeps Run disabled", async () => {
    const env = await renderEnv(jobInCleanup());
    expect(env.status).toBe(ENV_STATUS.FINALIZING);
    expect(canRunHeader("harness", env, true)).toBe(false);
  });

  it("shows Cancelling when the job poll carries a requested cancel", async () => {
    const env = await renderEnv(
      jobInCleanup({ cancel_requested_at: "2026-09-15T09:04:00Z" }),
    );
    expect(env.status).toBe(ENV_STATUS.CANCELLING);
    expect(canRunHeader("harness", env, true)).toBe(false);
  });

  it("keeps live needs_input buildStatus from the job poll over a stale building detail", async () => {
    const env = await renderEnv({
      ...RUNNING_JOB,
      job: { ...RUNNING_JOB.job, job_id: "job-fin" },
      status: {
        state: "parked",
        stage: "awaiting_user_input",
        updated_at: "2026-09-15T09:05:00Z",
      },
    });
    expect(env.status).toBe(ENV_STATUS.NEEDS_INPUT);
    expect(env.buildStatus).toBe(BUILD_STATUS.NEEDS_INPUT);
  });
});

describe("useEnvironment keeps the versions current", () => {
  const isVersionsCall = ([arg]) =>
    JSON.stringify(arg?.queryKey) ===
    JSON.stringify(["harness-env-versions", "job-done"]);
  const versionsCalls = (spy) => spy.mock.calls.filter(isVersionsCall).length;
  const isDraftsCall = ([arg]) =>
    JSON.stringify(arg?.queryKey) ===
    JSON.stringify(["harness-env-versions", "job-done", "drafts"]);
  const draftsCalls = (spy) => spy.mock.calls.filter(isDraftsCall).length;
  // A draft's own diff and members, which change as it is edited.
  const isDraftViewCall = ([arg]) =>
    ["diff", "members"].some(
      (sub) =>
        JSON.stringify(arg?.queryKey) ===
        JSON.stringify(["harness-env-versions", "job-done", sub]),
    );
  const atStage = (stage) => ({
    ...COMPLETED_JOB,
    status: { ...COMPLETED_JOB.status, stage },
  });
  const poll = (queryClient, job) => {
    getHarnessJob.mockResolvedValue(job);
    return queryClient.refetchQueries({
      queryKey: ["harness-job", "job-done"],
    });
  };
  const chatJobs = (conversationId) => {
    const conversation = { conversation_id: conversationId, messages: [] };
    return {
      busy: {
        ...COMPLETED_JOB,
        conversation: { ...conversation, state: "responding" },
      },
      idle: {
        ...COMPLETED_JOB,
        conversation: { ...conversation, state: "idle" },
      },
    };
  };

  it("does not refresh the versions when opening an environment that is already finished", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");

    const { result } = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });

    await waitFor(() =>
      expect(result.current.env?.name).toBe("Done Environment"),
    );
    expect(versionsCalls(spy)).toBe(0);
  });

  it("refreshes only the versions list once a build finishes while the page is open", async () => {
    getHarnessJob.mockResolvedValue(atStage("running"));
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    renderHook(() => useEnvironment("job-done"), { wrapper: Wrapper });
    await waitFor(() => expect(getHarnessJob).toHaveBeenCalled());
    expect(versionsCalls(spy)).toBe(0);

    await poll(queryClient, COMPLETED_JOB);

    await waitFor(() => expect(versionsCalls(spy)).toBe(1));
    // The list only: a version's own diff and scenarios never change.
    expect(spy.mock.calls.find(isVersionsCall)[0]).toMatchObject({
      exact: true,
    });
  });

  it("refreshes again after a later rebuild finishes", async () => {
    getHarnessJob.mockResolvedValue(COMPLETED_JOB);
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(result.current.env?.name).toBe("Done Environment"),
    );
    const finished = result.current.env.status;
    // Polls arrive seconds apart, so each stage renders before the next one.
    const pollAndRender = async (job, changed) => {
      await poll(queryClient, job);
      await waitFor(() =>
        changed
          ? expect(result.current.env.status).not.toBe(finished)
          : expect(result.current.env.status).toBe(finished),
      );
    };
    expect(versionsCalls(spy)).toBe(0);

    await pollAndRender(atStage("running"), true);
    await pollAndRender(COMPLETED_JOB, false);
    await waitFor(() => expect(versionsCalls(spy)).toBe(1));

    await pollAndRender(atStage("running"), true);
    await pollAndRender(COMPLETED_JOB, false);
    await waitFor(() => expect(versionsCalls(spy)).toBe(2));
  });

  it("does not refresh a finished environment's versions on switching to it", async () => {
    getHarnessJob.mockImplementation((id) =>
      Promise.resolve(
        id === "job-a" ? { ...atStage("running"), id: "job-a" } : COMPLETED_JOB,
      ),
    );
    const { queryClient, Wrapper } = makeWrapper();
    // The finished environment was opened before, so its job is already cached and
    // the switch goes straight from one environment's "running" to the other's end.
    queryClient.setQueryData(["harness-job", "job-done"], COMPLETED_JOB);
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { rerender } = renderHook(({ id }) => useEnvironment(id), {
      wrapper: Wrapper,
      initialProps: { id: "job-a" },
    });
    await waitFor(() =>
      expect(getHarnessJob).toHaveBeenCalledWith("job-a", {
        signal: expect.any(AbortSignal),
      }),
    );

    rerender({ id: "job-done" });
    await waitFor(() =>
      expect(getHarnessJob).toHaveBeenCalledWith("job-done", {
        signal: expect.any(AbortSignal),
      }),
    );

    expect(versionsCalls(spy)).toBe(0);
  });

  it("refreshes the versions, the unsaved changes with their diff and members, and the fix run, and nothing else, when a chat turn finishes", async () => {
    const { busy, idle } = chatJobs("c-turn");
    getHarnessJob.mockResolvedValue(busy);
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useEnvironment("job-done"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(result.current.env?.name).toBe("Done Environment"),
    );
    await waitFor(() => expect(getHarnessEnvironment).toHaveBeenCalled());
    const detailFetches = getHarnessEnvironment.mock.calls.length;
    expect(versionsCalls(spy)).toBe(0);

    await poll(queryClient, idle);

    await waitFor(() => expect(versionsCalls(spy)).toBe(1));
    expect(draftsCalls(spy)).toBe(1);
    expect(spy.mock.calls.filter(isDraftViewCall)).toHaveLength(2);
    expect(
      spy.mock.calls.every(
        (call) =>
          isVersionsCall(call) ||
          isDraftsCall(call) ||
          isDraftViewCall(call) ||
          call[0]?.queryKey?.[0] === "harness-readiness-fix",
      ),
    ).toBe(true);
    expect(getHarnessEnvironment.mock.calls.length).toBe(detailFetches);
  });

  it("refreshes the versions again once the turn's background save has had time to land", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { busy, idle } = chatJobs("c-grace-hook");
      getHarnessJob.mockResolvedValue(busy);
      const { queryClient, Wrapper } = makeWrapper();
      const spy = vi.spyOn(queryClient, "invalidateQueries");
      const { result } = renderHook(() => useEnvironment("job-done"), {
        wrapper: Wrapper,
      });
      await waitFor(() =>
        expect(result.current.env?.name).toBe("Done Environment"),
      );
      await poll(queryClient, idle);
      await waitFor(() => expect(versionsCalls(spy)).toBe(1));

      vi.advanceTimersByTime(SAVE_GRACE_MS - 1000);
      expect(versionsCalls(spy)).toBe(1);
      expect(draftsCalls(spy)).toBe(1);
      vi.advanceTimersByTime(1000);

      await waitFor(() => expect(versionsCalls(spy)).toBe(2));
      expect(draftsCalls(spy)).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("waits as long as the server holds a finished turn's publish", () => {
    expect(SAVE_GRACE_MS).toBe(60000);
  });

  it("reports chat as saving for the grace period after a turn ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { busy, idle } = chatJobs("c-saving");
      getHarnessJob.mockResolvedValue(busy);
      const { queryClient, Wrapper } = makeWrapper();
      const { result } = renderHook(() => useEnvironment("job-done"), {
        wrapper: Wrapper,
      });
      await waitFor(() =>
        expect(result.current.env?.name).toBe("Done Environment"),
      );
      expect(result.current.chatSaving).toBe(false);

      await poll(queryClient, idle);
      await waitFor(() => expect(result.current.chatSaving).toBe(true));

      act(() => vi.advanceTimersByTime(SAVE_GRACE_MS - 1000));
      expect(result.current.chatSaving).toBe(true);
      act(() => vi.advanceTimersByTime(1000));
      await waitFor(() => expect(result.current.chatSaving).toBe(false));
    } finally {
      vi.useRealTimers();
    }
  });

  it("drops the pending refresh when the page closes before the save lands", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { busy, idle } = chatJobs("c-unmount");
      getHarnessJob.mockResolvedValue(busy);
      const { queryClient, Wrapper } = makeWrapper();
      const spy = vi.spyOn(queryClient, "invalidateQueries");
      const { result, unmount } = renderHook(() => useEnvironment("job-done"), {
        wrapper: Wrapper,
      });
      await waitFor(() =>
        expect(result.current.env?.name).toBe("Done Environment"),
      );
      await poll(queryClient, idle);
      await waitFor(() => expect(versionsCalls(spy)).toBe(1));

      unmount();
      vi.advanceTimersByTime(SAVE_GRACE_MS);

      expect(versionsCalls(spy)).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("harnessEnvironmentQuery", () => {
  it("serves a detail read in the last 30s to every panel that mounts", async () => {
    getHarnessEnvironment.mockReset();
    getHarnessEnvironment.mockResolvedValue({ id: "env-1" });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    await client.fetchQuery(harnessEnvironmentQuery("env-1"));
    await client.fetchQuery(harnessEnvironmentQuery("env-1"));
    expect(getHarnessEnvironment).toHaveBeenCalledTimes(1);

    await client.invalidateQueries({ queryKey: ["harness-environment"] });
    await client.fetchQuery(harnessEnvironmentQuery("env-1"));
    expect(getHarnessEnvironment).toHaveBeenCalledTimes(2);
  });
});

describe("harnessJobQuery", () => {
  const events = (from, to) =>
    Array.from({ length: to - from + 1 }, (_, i) => ({
      event_id: `e${from + i}`,
      sequence: from + i,
    }));
  const answer = (conversation) => ({
    status: { stage: "completed" },
    conversation: { conversation_id: "c1", messages: [], ...conversation },
  });
  const starts = (oldest_sequence, has_older) => ({
    events: { oldest_sequence, has_older },
  });
  // What the cache holds after the server answers each of these in turn.
  const held = async (...answers) => {
    getHarnessJob.mockReset();
    const client = new QueryClient();
    const query = {
      ...harnessJobQuery("env-1", { queryClient: client }),
      staleTime: 0,
    };
    answers.forEach((one) => getHarnessJob.mockResolvedValueOnce(one));
    while (getHarnessJob.mock.calls.length < answers.length) {
      await client.fetchQuery(query);
    }
    const { conversation } = client.getQueryData(query.queryKey);
    return {
      conversation,
      sequences: conversation.events?.map((one) => one.sequence),
      start: conversation.history?.events,
      asked: getHarnessJob.mock.calls.map(([, options]) => options.eventsAfter),
    };
  };

  it("asks only for the newer chat events and keeps the ones held", async () => {
    const { sequences, start, asked } = await held(
      answer({ events: events(3, 5), history: starts(3, true) }),
      answer({ events: events(6, 6), history: {} }),
      answer({ events: [], history: {} }),
    );
    expect(sequences).toEqual([3, 4, 5, 6]);
    expect(start).toEqual({ oldest_sequence: 3, has_older: true });
    expect(asked).toEqual([undefined, 5, 6]);
  });

  it("reads on until it has caught up, when more than a page is new", async () => {
    const { sequences, asked } = await held(
      answer({ events: events(1, 2) }),
      answer({ events: events(3, 5), events_has_newer: true }),
      answer({ events: events(6, 7), events_has_newer: false }),
    );
    expect(sequences).toEqual([1, 2, 3, 4, 5, 6, 7]);
    expect(asked).toEqual([undefined, 2, 5]);
  });

  it("starts over when events were missed, rather than leave a gap", async () => {
    const { sequences, start } = await held(
      answer({ events: events(1, 3), history: starts(1, false) }),
      answer({ events: events(7, 9), history: starts(7, true) }),
    );
    expect(sequences).toEqual([7, 8, 9]);
    expect(start).toEqual({ oldest_sequence: 7, has_older: true });
  });

  it("reads a new conversation whole, without the old one's events", async () => {
    const { sequences, asked } = await held(
      answer({ events: events(1, 3) }),
      answer({ conversation_id: "c2", events: [] }),
      answer({ conversation_id: "c2", events: events(1, 2) }),
    );
    expect(sequences).toEqual([1, 2]);
    expect(asked).toEqual([undefined, 3, undefined]);
  });

  it("reads a design's chat from the start on its first read", async () => {
    const design = (conversation) => ({
      ...answer(conversation),
      status: { stage: "generating_scenarios" },
      job: { metadata: { design: {} } },
    });
    const { sequences, asked } = await held(
      design({ events: events(4, 5), history: starts(4, true) }),
      design({ events: events(1, 3), events_has_newer: true }),
      design({ events: events(4, 5), events_has_newer: false }),
    );
    expect(sequences).toEqual([1, 2, 3, 4, 5]);
    expect(asked).toEqual([undefined, 0, 3]);
  });

  it("leaves a finished design's older chat unread", async () => {
    const done = (conversation) => ({
      ...answer(conversation),
      status: { stage: "completed" },
      job: { metadata: { design: {} } },
    });
    const { asked } = await held(
      done({ events: events(4, 5), history: starts(4, true) }),
      done({ events: [], history: {} }),
    );
    expect(asked).toEqual([undefined, 5]);
  });

  it("reads the job whole where the provider refuses the cursor", async () => {
    const { sequences, asked } = await held(
      answer({ events: events(1, 2) }),
      Promise.reject(Object.assign(new Error("refused"), { statusCode: 501 })),
      answer({ events: events(2, 3) }),
    );
    expect(sequences).toEqual([1, 2, 3]);
    expect(asked.at(-1)).toBeUndefined();
  });

  describe("messages", () => {
    const messages = (from, to, content = "") =>
      Array.from({ length: to - from + 1 }, (_, i) => ({
        message_id: `m${from + i}`,
        sequence: from + i,
        content,
      }));
    const window = (oldest_sequence, has_older) => ({
      messages: { oldest_sequence, has_older },
    });
    const ids = (list) => list.map((one) => one.message_id);

    it("keeps one that slid out of the newest, apart from the ones the server still sends", async () => {
      const { conversation } = await held(
        answer({ messages: messages(1, 3), history: window(1, false) }),
        answer({
          messages: messages(3, 5, "edited"),
          history: window(3, true),
        }),
        answer({ messages: messages(4, 6), history: window(4, true) }),
      );
      expect(ids(conversation.older_messages)).toEqual(["m1", "m2", "m3"]);
      expect(conversation.older_messages[2].content).toBe("edited");
      expect(ids(conversation.messages)).toEqual(["m4", "m5", "m6"]);
      expect(conversation.history.messages).toEqual({
        oldest_sequence: 1,
        has_older: false,
      });
    });

    it("starts over when some were missed, rather than leave a gap", async () => {
      const { conversation } = await held(
        answer({ messages: messages(1, 3), history: window(1, false) }),
        answer({ messages: messages(7, 9), history: window(7, true) }),
      );
      expect(conversation.older_messages).toEqual([]);
      expect(conversation.history.messages).toEqual({
        oldest_sequence: 7,
        has_older: true,
      });
    });

    describe("read around one far back", () => {
      const answers = [
        answer({ messages: messages(7, 9), history: window(7, true) }),
        answer({ messages: messages(8, 10), history: window(8, true) }),
      ];
      const around = (from, to) => ({
        around: { messages: messages(from, to), has_older: true },
      });

      it("stay apart while some between aren't loaded, also after a poll", async () => {
        const { conversation } = await held(
          {
            ...answers[0],
            conversation: { ...answers[0].conversation, ...around(2, 4) },
          },
          answers[1],
        );
        expect(ids(conversation.around.messages)).toEqual(["m2", "m3", "m4"]);
        expect(ids(conversation.older_messages)).toEqual(["m7"]);
        expect(conversation.history.messages.oldest_sequence).toBe(7);
      });

      it("join the rest once they reach it", async () => {
        const { conversation } = await held(answers[0], {
          ...answers[1],
          conversation: { ...answers[1].conversation, ...around(3, 6) },
        });
        expect(conversation.around).toBeNull();
        expect(ids(conversation.older_messages)).toEqual([
          "m3",
          "m4",
          "m5",
          "m6",
          "m7",
        ]);
        expect(conversation.history.messages).toMatchObject({
          oldest_sequence: 3,
          has_older: true,
        });
      });
    });
  });
});

describe("jobRefetchInterval", () => {
  const completed = (conversation) => ({
    status: { stage: "completed" },
    conversation,
  });

  it("keeps polling until an automatic adaptation records its run outcome", () => {
    const pending = {
      status: { state: "completed", stage: "completed" },
      job: {
        metadata: {
          adaptation: { mode: "run" },
          adaptation_result: { composition_id: "env-1" },
        },
      },
    };
    expect(jobRefetchInterval(pending)).toBe(5000);
    for (const outcome of [
      { run: { run_test_id: "rt-1", test_execution_id: "te-1" } },
      { run_failure: { code: "usage_limit_reached" } },
      { run_failure: {} },
      { compose: { message: "no matching tools" } },
      { compose: {} },
    ]) {
      expect(
        jobRefetchInterval({
          ...pending,
          job: {
            metadata: {
              ...pending.job.metadata,
              adaptation_result: {
                ...pending.job.metadata.adaptation_result,
                ...outcome,
              },
            },
          },
        }),
      ).toBe(false);
    }
    expect(
      jobRefetchInterval({
        ...pending,
        status: { state: "failed", stage: "failed" },
      }),
    ).toBe(false);
  });

  it("keeps fallback polling at >= 5s while a chat turn is in flight", () => {
    const busy = completed({ conversation_id: "c-busy", state: "responding" });
    expect(jobRefetchInterval(busy, 0)).toBe(5000);
  });

  it("keeps polling a finished environment for a while after a turn ends, then stops", () => {
    jobRefetchInterval(
      completed({ conversation_id: "c-grace", state: "responding" }),
      1000,
    );
    const idle = completed({ conversation_id: "c-grace", state: "idle" });

    expect(jobRefetchInterval(idle, 1000 + SAVE_GRACE_MS - 1)).toBeGreaterThan(
      0,
    );
    expect(jobRefetchInterval(idle, 1000 + SAVE_GRACE_MS)).toBe(false);
  });

  it("forgets the chats it was following once the person signs out", () => {
    jobRefetchInterval(
      completed({ conversation_id: "c-signed-out", state: "responding" }),
      1000,
    );
    const idle = completed({ conversation_id: "c-signed-out", state: "idle" });
    expect(jobRefetchInterval(idle, 1001)).toBeGreaterThan(0);

    resetUserStore("environment-chat-grace");
    expect(jobRefetchInterval(idle, 1001)).toBe(false);
  });

  it("polls slowly while the design waits for approval", () => {
    const parked = { status: { stage: "awaiting_approval" } };
    expect(jobRefetchInterval(parked, 0)).toBe(PARKED_REFETCH_MS);
    expect(jobRefetchInterval({ status: { stage: "authoring" } }, 0)).toBe(
      5000,
    );
  });

  it("keeps fallback polling at >= 5s while sources are reading or accepting, and parks when source read fails", () => {
    expect(
      jobRefetchInterval({ status: { stage: "reading_sources" } }, 0),
    ).toBe(5000);
    expect(
      jobRefetchInterval({ status: { stage: "applying_sources" } }, 0),
    ).toBe(5000);
    expect(
      jobRefetchInterval(
        {
          status: { stage: "awaiting_approval" },
          job: { metadata: { source_review: { state: "reading" } } },
        },
        0,
      ),
    ).toBe(5000);
    expect(
      jobRefetchInterval(
        {
          status: { stage: "awaiting_source_review" },
          job: { metadata: { source_review: { state: "accepting" } } },
        },
        0,
      ),
    ).toBe(5000);
    expect(
      jobRefetchInterval(
        {
          status: { stage: "source_read_failed" },
          job: {
            metadata: {
              source_review: { state: "needs_repair", failed: true },
            },
          },
        },
        0,
      ),
    ).toBe(PARKED_REFETCH_MS);
    expect(
      jobRefetchInterval(
        {
          status: { stage: "source_needs_repair" },
          job: {
            metadata: {
              source_review: { state: "needs_repair", failed: false },
            },
          },
        },
        0,
      ),
    ).toBe(PARKED_REFETCH_MS);
  });

  it("polls slowly at PARKED_REFETCH_MS while parked for user input", () => {
    expect(
      jobRefetchInterval(
        { status: { state: "parked", stage: "awaiting_user_input" } },
        0,
      ),
    ).toBe(PARKED_REFETCH_MS);
    expect(
      jobRefetchInterval({ status: { stage: "needs_input" } }, 0),
    ).toBe(PARKED_REFETCH_MS);
    expect(
      jobRefetchInterval(
        {
          status: {
            stage: "awaiting_user_input",
            cancel_requested_at: "2026-12-11T09:00:00Z",
          },
        },
        0,
      ),
    ).toBe(5000);
  });

  it("stops polling for terminal canceled and failed stages", () => {
    expect(jobRefetchInterval({ status: { stage: "canceled" } }, 0)).toBe(
      false,
    );
    expect(jobRefetchInterval({ status: { stage: "failed" } }, 0)).toBe(false);
  });

  it("does not poll a finished environment whose chat was never busy here", () => {
    const quiet = completed({ conversation_id: "c-quiet", state: "idle" });
    expect(jobRefetchInterval(quiet, 0)).toBe(false);
    expect(jobRefetchInterval(completed(undefined), 0)).toBe(false);
  });
});

describe("building environment scenario counts", () => {
  it("carries job.scenario_count onto env.counts before the contract lands", () => {
    const { env } = harnessJobToEnvironment({
      job: {
        job_id: "job-build-30",
        scenario_count: 30,
        metadata: { name: "oss-e2e-react-agent environment" },
      },
      status: { stage: "understanding_agent" },
      stage_outputs: [],
    });
    expect(env.counts).toEqual({ scenarios: 30 });
  });

  it("preserves detail overview.scenario_count in useEnvironment before contract is ready", async () => {
    getHarnessJob.mockResolvedValue({
      job: {
        job_id: "job-early-30",
        scenario_count: 30,
        metadata: { name: "oss-e2e-react-agent environment" },
      },
      status: { stage: "understanding_agent" },
      stage_outputs: [],
    });
    getHarnessEnvironment.mockResolvedValue({
      id: "job-early-30",
      overview: {
        id: "job-early-30",
        name: "oss-e2e-react-agent environment",
        status: "building",
        stage: "understanding_agent",
        scenario_count: 30,
        agent: {
          id: "agent-1",
          name: "oss-e2e-react-agent",
          active_version: "v1",
        },
      },
      contract: null,
      world: null,
      scenarios: [],
      evaluations: { selected: [], suggested: [], results: [] },
      settings: {},
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("job-early-30"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(result.current.env?.testSubject?.name).toBe("oss-e2e-react-agent"),
    );
    expect(result.current.detailReady).toBe(false);
    expect(result.current.env?.counts?.scenarios).toBe(30);
  });

  it.each([
    ["http", "chat"],
    ["auto", undefined],
  ])(
    "takes the channel of a %s agent before the contract is ready",
    async (connector, surface) => {
      const id = `job-channel-${connector}`;
      getHarnessJob.mockResolvedValue({
        job: { job_id: id, metadata: { name: "env" } },
        status: { stage: "understanding_agent" },
        stage_outputs: [],
      });
      getHarnessEnvironment.mockResolvedValue({
        id,
        overview: {
          id,
          name: "env",
          status: "building",
          stage: "understanding_agent",
          agent_type: "chat",
          agent: { id: "agent-1", name: "agent", active_version: "v1" },
        },
        contract: null,
        world: null,
        scenarios: [],
        evaluations: { selected: [], suggested: [], results: [] },
        settings: { agent: { connector } },
      });
      const { Wrapper } = makeWrapper();
      const { result } = renderHook(() => useEnvironment(id), {
        wrapper: Wrapper,
      });
      await waitFor(() =>
        expect(result.current.env?.connector).toBe(connector),
      );
      expect(result.current.detailReady).toBe(false);
      expect(result.current.env?.surface).toBe(surface);
    },
  );

  it("lets the live job poll scenario_count win over a stale early detail count", async () => {
    getHarnessJob.mockResolvedValue({
      job: {
        job_id: "job-live-28",
        scenario_count: 28,
        metadata: { name: "env" },
      },
      status: { stage: "generating_scenarios" },
      stage_outputs: [],
    });
    getHarnessEnvironment.mockResolvedValue({
      id: "job-live-28",
      overview: {
        id: "job-live-28",
        name: "env",
        status: "building",
        stage: "generating_scenarios",
        scenario_count: 30,
        agent: { id: "agent-1", name: "agent", active_version: "v1" },
      },
      contract: null,
      world: null,
      scenarios: [],
      evaluations: { selected: [], suggested: [], results: [] },
      settings: {},
    });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(() => useEnvironment("job-live-28"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(result.current.env?.testSubject?.name).toBe("agent"),
    );
    expect(result.current.env?.counts?.scenarios).toBe(28);
  });

  it("uses written scenarios instead of target count for a stopped build", () => {
    const scenarios = Array.from({ length: 12 }, (_, i) => ({
      id: `s${i}`,
      name: `s${i}`,
    }));
    const stoppedWithTarget = {
      job: { job_id: "j1", scenario_count: 30, metadata: { name: "x" } },
      status: { stage: "failed" },
      scenarios,
      stage_outputs: [],
    };
    expect(harnessJobToEnvironment(stoppedWithTarget).env.counts).toEqual({
      scenarios: 12,
    });

    const stoppedWithZeroTarget = {
      job: { job_id: "j2", scenario_count: 0, metadata: { name: "x" } },
      status: { stage: "failed" },
      scenarios,
      stage_outputs: [],
    };
    expect(harnessJobToEnvironment(stoppedWithZeroTarget).env.counts).toEqual({
      scenarios: 12,
    });
  });
});

describe("isVersioningPending and canRunHeader gating", () => {
  const readyEnv = (versioning) => ({
    status: ENV_STATUS.READY,
    platform: { runTestId: "rt-1" },
    versioning,
  });

  it("blocks running while the harness job detail read is still pending and versioning is unknown", () => {
    const env = readyEnv(null);
    const pending = isVersioningPending("harness", env, true);
    expect(pending).toBe(true);
    expect(canRunHeader("harness", env, true, { versioningPending: pending })).toBe(
      false,
    );
  });

  it("allows running once versioning resolves on or off", () => {
    const versionedEnv = readyEnv({ enabled: true });
    const unversionedEnv = readyEnv({ enabled: false });
    const settledNullEnv = readyEnv(null);

    expect(isVersioningPending("harness", versionedEnv, true)).toBe(false);
    expect(isVersioningPending("harness", versionedEnv, false)).toBe(false);
    expect(
      canRunHeader("harness", versionedEnv, true, { versioningPending: false }),
    ).toBe(true);

    expect(isVersioningPending("harness", unversionedEnv, false)).toBe(false);
    expect(
      canRunHeader("harness", unversionedEnv, true, { versioningPending: false }),
    ).toBe(true);

    expect(isVersioningPending("harness", settledNullEnv, false)).toBe(false);
    expect(
      canRunHeader("harness", settledNullEnv, true, { versioningPending: false }),
    ).toBe(true);
  });

  it("never blocks non-harness environments on job detail pending state", () => {
    expect(isVersioningPending("local", readyEnv(null), true)).toBe(false);
    expect(canRunHeader("local", readyEnv(null), true, { versioningPending: true })).toBe(
      true,
    );
  });
});
