import { describe, it, expect } from "vitest";
import {
  harnessJobToRow,
  harnessEnvToRow,
  buildStatusFor,
  jobStatusFor,
  envStatusFor,
  isStaleInProgress,
  STALE_IN_PROGRESS_MS,
} from "src/api/simulate-environments/harnessJobToRow";
import {
  ENV_STATUS,
  BUILD_STATUS,
  NOT_PROVIDED,
} from "../environmentStatus";

const item = ({
  stage,
  connectors,
  metadata,
  jobId = "job-1",
  updatedAt,
} = {}) => ({
  job: { job_id: jobId, metadata },
  status: { stage, updated_at: updatedAt },
  credentials: { detected_connectors: connectors },
});

describe("harnessJobToRow", () => {
  it("maps the id, name and updated timestamp from the job/status", () => {
    const row = harnessJobToRow(
      item({
        stage: "completed",
        metadata: { name: "Support Line" },
        updatedAt: "2026-09-15T09:00:00Z",
      }),
    );
    expect(row.id).toBe("job-1");
    expect(row.name).toBe("Support Line");
    expect(row.updatedAt).toBe("2026-09-15T09:00:00Z");
  });

  it.each([
    ["completed", ENV_STATUS.READY],
    ["failed", ENV_STATUS.FAILED],
    ["canceled", ENV_STATUS.CANCELLED],
    ["cancelling", ENV_STATUS.CANCELLING],
    ["running", ENV_STATUS.RUNNING],
    ["cleaning_up", ENV_STATUS.FINALIZING],
    ["finalizing", ENV_STATUS.FINALIZING],
    ["queued", ENV_STATUS.BUILDING],
    ["waiting_for_capacity", ENV_STATUS.WAITING_FOR_CAPACITY],
    ["generating_environment", ENV_STATUS.BUILDING],
  ])("maps stage %s to status %s", (stage, status) => {
    expect(harnessJobToRow(item({ stage })).status).toBe(status);
  });

  it("reads voice from a detected voice connector, even alongside http", () => {
    expect(
      harnessJobToRow(item({ connectors: ["http", "vapi"] })).agentType,
    ).toBe("voice");
  });

  it("reads text from a detected non-voice connector", () => {
    expect(harnessJobToRow(item({ connectors: ["http"] })).agentType).toBe(
      "text",
    );
  });

  it("leaves the agent type unidentified (null) when nothing is detected", () => {
    // Nothing detected — we can't tell the modality, so don't misreport it as
    // Chat. The table renders null as "Not identified".
    expect(harnessJobToRow(item({ connectors: [] })).agentType).toBeNull();
  });

  it("supplies null/zero placeholders for the fields the list cannot fill", () => {
    const row = harnessJobToRow(item({ stage: "completed" }));
    expect(row.description).toBeNull();
    expect(row.tools).toBeNull();
    expect(row.scenarios).toBeNull();
    expect(row.subgoals).toBeNull();
    expect(row.buildProgress).toBeNull();
    expect(row.runsTotal).toBe(0);
  });

  it("is null-safe on an empty item", () => {
    const row = harnessJobToRow(undefined);
    expect(row.id).toBeUndefined();
    expect(row.status).toBe(ENV_STATUS.BUILDING);
    expect(row.agentType).toBeNull();
    expect(row.updatedAt).toBeNull();
  });
});

describe("harnessEnvToRow", () => {
  const env = (over = {}) => ({
    id: "env-1",
    name: "Support Line",
    description: "Handles inbound billing calls",
    source_kind: "provider",
    agent_type: "voice",
    status: "completed",
    stage: "completed",
    scenario_count: 12,
    tools_count: 4,
    last_updated: "2026-09-15T09:00:00Z",
    created_at: "2026-09-10T09:00:00Z",
    ...over,
  });

  it("maps the real description, tool and scenario counts and the status pill", () => {
    const row = harnessEnvToRow(env());
    expect(row).toMatchObject({
      id: "env-1",
      name: "Support Line",
      description: "Handles inbound billing calls",
      status: ENV_STATUS.READY,
      staleBuild: false,
      agentType: "voice",
      tools: 4,
      scenarios: 12,
      updatedAt: "2026-09-15T09:00:00Z",
    });
  });

  it("marks stale runtime builds (>24h with no progress) as failed while excluding reads, sources, and queued stages", () => {
    const baseMs = Date.parse("2026-09-15T09:00:00Z");
    const staleIso = new Date(
      Date.now() - STALE_IN_PROGRESS_MS - 60_000,
    ).toISOString();
    const freshIso = new Date(Date.now() - 60_000).toISOString();

    expect(
      isStaleInProgress(
        ENV_STATUS.BUILDING,
        "2026-09-15T09:00:00Z",
        baseMs + STALE_IN_PROGRESS_MS + 1000,
        "generating_environment",
      ),
    ).toBe(true);
    expect(
      isStaleInProgress(
        ENV_STATUS.BUILDING,
        "2026-09-15T09:00:00Z",
        baseMs + STALE_IN_PROGRESS_MS,
        "generating_environment",
      ),
    ).toBe(false);
    expect(
      isStaleInProgress(
        ENV_STATUS.FINALIZING,
        "2026-09-15T09:00:00Z",
        baseMs + STALE_IN_PROGRESS_MS - 1000,
        "finalizing",
      ),
    ).toBe(false);
    expect(
      isStaleInProgress(
        ENV_STATUS.READY,
        "2026-09-15T09:00:00Z",
        baseMs + STALE_IN_PROGRESS_MS * 10,
        "completed",
      ),
    ).toBe(false);
    expect(
      isStaleInProgress(
        ENV_STATUS.BUILDING,
        "2026-09-15T09:00:00Z",
        baseMs + STALE_IN_PROGRESS_MS + 1000,
        null,
      ),
    ).toBe(false);
    expect(
      isStaleInProgress(
        ENV_STATUS.READING,
        "2026-09-15T09:00:00Z",
        baseMs + STALE_IN_PROGRESS_MS + 1000,
        "understanding_agent",
      ),
    ).toBe(false);

    const staleBuilding = harnessEnvToRow(
      env({
        status: "building",
        stage: "generating_environment",
        last_updated: staleIso,
      }),
    );
    expect(staleBuilding.status).toBe(ENV_STATUS.FAILED);
    expect(staleBuilding.staleBuild).toBe(true);

    const staleFinalizing = harnessEnvToRow(
      env({
        status: "building",
        stage: "finalizing",
        last_updated: staleIso,
      }),
    );
    expect(staleFinalizing.status).toBe(ENV_STATUS.FAILED);
    expect(staleFinalizing.staleBuild).toBe(true);

    const freshBuilding = harnessEnvToRow(
      env({
        status: "building",
        stage: "generating_environment",
        last_updated: freshIso,
      }),
    );
    expect(freshBuilding.status).toBe(ENV_STATUS.BUILDING);
    expect(freshBuilding.staleBuild).toBe(false);

    const requeuedBuild = harnessEnvToRow(
      env({ status: "building", stage: "queued", last_updated: staleIso }),
    );
    expect(requeuedBuild.status).toBe(ENV_STATUS.BUILDING);
    expect(requeuedBuild.staleBuild).toBe(false);

    const retriedRead = harnessEnvToRow(
      env({
        status: "reading",
        stage: "understanding_agent",
        last_updated: staleIso,
      }),
    );
    expect(retriedRead.status).toBe(ENV_STATUS.READING);
    expect(retriedRead.staleBuild).toBe(false);

    const readingSources = harnessEnvToRow(
      env({
        status: "reading_sources",
        stage: "reading_sources",
        last_updated: staleIso,
      }),
    );
    expect(readingSources.status).toBe(ENV_STATUS.READING_SOURCES);
    expect(readingSources.staleBuild).toBe(false);

    const applyingSources = harnessEnvToRow(
      env({
        status: "applying_sources",
        stage: "applying_sources",
        last_updated: staleIso,
      }),
    );
    expect(applyingSources.status).toBe(ENV_STATUS.APPLYING_SOURCES);
    expect(applyingSources.staleBuild).toBe(false);

    const addingSources = harnessEnvToRow(
      env({
        status: "adding_sources",
        stage: "awaiting_source_review",
        last_updated: staleIso,
      }),
    );
    expect(addingSources.status).toBe(ENV_STATUS.ADDING_SOURCES);
    expect(addingSources.staleBuild).toBe(false);

    const designingRow = harnessEnvToRow(
      env({
        status: "designing",
        stage: "understanding_agent",
        last_updated: staleIso,
      }),
    );
    expect(designingRow.status).toBe(ENV_STATUS.BUILDING);
    expect(designingRow.staleBuild).toBe(false);

    const adaptationRow = harnessEnvToRow(
      env({
        source_kind: "adaptation_run",
        status: "building",
        stage: "finalizing",
        last_updated: staleIso,
      }),
    );
    expect(adaptationRow.status).toBe(ENV_STATUS.BUILDING);
    expect(adaptationRow.staleBuild).toBe(false);
  });

  it("maps chat to the text agent type and falls back to created_at", () => {
    const row = harnessEnvToRow(
      env({ agent_type: "chat", last_updated: null }),
    );
    expect(row.agentType).toBe("text");
    expect(row.updatedAt).toBe("2026-09-10T09:00:00Z");
  });

  it("maps browser and computer to their agent types", () => {
    expect(harnessEnvToRow(env({ agent_type: "browser" })).agentType).toBe(
      "browser",
    );
    expect(harnessEnvToRow(env({ agent_type: "computer" })).agentType).toBe(
      "computer",
    );
  });

  it("keeps sub-goals, runs and domain null when the backend omits them", () => {
    const row = harnessEnvToRow(env());
    expect(row.subgoals).toBeNull();
    expect(row.runsTotal).toBeNull();
    expect(row.domain).toBeNull();
    expect(row.buildProgress).toBeNull();
  });

  it("reads the §1 domain, sub_goals_count and runs_count once served", () => {
    const row = harnessEnvToRow(
      env({ domain: "billing", sub_goals_count: 3, runs_count: 7 }),
    );
    expect(row.domain).toBe("billing");
    expect(row.subgoals).toBe(3);
    expect(row.runsTotal).toBe(7);
  });

  it("passes a null description and tool count through unchanged", () => {
    const row = harnessEnvToRow(env({ description: null, tools_count: null }));
    expect(row.description).toBeNull();
    expect(row.tools).toBeNull();
  });

  it("is null-safe on an empty item and invents nothing", () => {
    const row = harnessEnvToRow(undefined);
    expect(row.id).toBeUndefined();
    // No fabricated status / agent type — a missing value passes through as
    // undefined rather than a plausible-looking "building" / "chat".
    expect(row.status).toBeUndefined();
    expect(row.agentType).toBeUndefined();
    expect(row.updatedAt).toBeNull();
  });
});

describe("buildStatusFor", () => {
  it("maps completed → ready", () => {
    expect(buildStatusFor("completed")).toBe(BUILD_STATUS.READY);
  });

  it("maps failed and canceled → failed (the bug: they used to read as building)", () => {
    expect(buildStatusFor("failed")).toBe(BUILD_STATUS.FAILED);
    expect(buildStatusFor("canceled")).toBe(BUILD_STATUS.FAILED);
  });

  it("maps awaiting_user_input and needs_input → needs_input", () => {
    expect(buildStatusFor("awaiting_user_input")).toBe(
      BUILD_STATUS.NEEDS_INPUT,
    );
    expect(buildStatusFor("needs_input")).toBe(BUILD_STATUS.NEEDS_INPUT);
  });

  it("maps every stage before completed → building", () => {
    ["running", "finalizing", "cleaning_up"].forEach((s) =>
      expect(buildStatusFor(s)).toBe(BUILD_STATUS.BUILDING),
    );
  });

  it("maps every stage before the agent connects → building", () => {
    [
      "queued",
      "acquiring_source",
      "generating_environment",
      "generating_scenarios",
      undefined,
    ].forEach((s) => expect(buildStatusFor(s)).toBe(BUILD_STATUS.BUILDING));
  });
});

describe("jobStatusFor", () => {
  const cancel = "2026-09-25T08:00:00Z";

  it.each([
    ["cleaning_up", cancel, ENV_STATUS.CANCELLING],
    ["running", cancel, ENV_STATUS.CANCELLING],
    ["generating_scenarios", cancel, ENV_STATUS.CANCELLING],
    ["canceled", cancel, ENV_STATUS.CANCELLED],
    ["completed", cancel, ENV_STATUS.READY],
    ["failed", cancel, ENV_STATUS.FAILED],
    ["cleaning_up", null, ENV_STATUS.FINALIZING],
    ["running", null, ENV_STATUS.RUNNING],
    ["understanding_agent", null, ENV_STATUS.BUILDING],
    ["acquiring_source", null, ENV_STATUS.BUILDING],
    ["generating_environment", null, ENV_STATUS.BUILDING],
    ["awaiting_approval", null, ENV_STATUS.AWAITING_APPROVAL],
    ["awaiting_user_input", null, ENV_STATUS.NEEDS_INPUT],
    ["reading_sources", null, ENV_STATUS.READING_SOURCES],
    ["source_read_failed", null, ENV_STATUS.SOURCE_FAILED],
    ["source_needs_repair", null, ENV_STATUS.NEEDS_REVIEW],
  ])(
    "stage %s with cancel_requested_at=%s reads %s",
    (stage, cancelAt, expected) => {
      expect(jobStatusFor({ stage, cancel_requested_at: cancelAt })).toBe(
        expected,
      );
    },
  );

  it("shows a design review reading its agent as Reading in the list, while it still builds for every action", () => {
    const row = harnessJobToRow(
      item({
        stage: "understanding_agent",
        metadata: { design_review: { status: "reading" } },
      }),
    );
    expect(row.status).toBe(ENV_STATUS.READING);
    expect(buildStatusFor("understanding_agent")).toBe(BUILD_STATUS.BUILDING);
  });

  it.each([
    ["a plain build", undefined],
    ["an adaptation", { adaptation: { mode: "review" } }],
    ["an approved design", { design_review: { status: "approved" } }],
  ])("shows %s understanding the agent as Building", (_, metadata) => {
    expect(
      harnessJobToRow(item({ stage: "understanding_agent", metadata })).status,
    ).toBe(ENV_STATUS.BUILDING);
  });

  it("lets a stopped or cancelling build win over a reading design", () => {
    const job = { metadata: { design_review: { status: "reading" } } };
    expect(jobStatusFor({ stage: "failed" }, job)).toBe(ENV_STATUS.FAILED);
    expect(
      jobStatusFor(
        { stage: "understanding_agent", cancel_requested_at: cancel },
        job,
      ),
    ).toBe(ENV_STATUS.CANCELLING);
  });

  it("drives the jobs-list row, so a cancel in flight reads Cancelling there too", () => {
    const row = harnessJobToRow({
      job: { job_id: "job-1" },
      status: { stage: "cleaning_up", cancel_requested_at: cancel },
    });
    expect(row.status).toBe(ENV_STATUS.CANCELLING);
  });
});

describe("envStatusFor", () => {
  it.each([
    ["cleaning_up", ENV_STATUS.RUNNING, ENV_STATUS.FINALIZING],
    ["finalizing", ENV_STATUS.RUNNING, ENV_STATUS.FINALIZING],
    ["cancelling", ENV_STATUS.RUNNING, ENV_STATUS.CANCELLING],
    ["cancelling", ENV_STATUS.BUILDING, ENV_STATUS.CANCELLING],
    ["cancelling", ENV_STATUS.READING, ENV_STATUS.CANCELLING],
    ["cancelling", ENV_STATUS.AWAITING_APPROVAL, ENV_STATUS.CANCELLING],
    ["cancelling", ENV_STATUS.READING_SOURCES, ENV_STATUS.CANCELLING],
    ["cancelling", ENV_STATUS.FAILED, ENV_STATUS.FAILED],
    ["cancelling", "completed", ENV_STATUS.READY],
    ["canceled", ENV_STATUS.FAILED, ENV_STATUS.CANCELLED],
    ["running", ENV_STATUS.RUNNING, ENV_STATUS.RUNNING],
    ["failed", ENV_STATUS.FAILED, ENV_STATUS.FAILED],
    ["generating_scenarios", ENV_STATUS.BUILDING, ENV_STATUS.BUILDING],
    ["understanding_agent", ENV_STATUS.BUILDING, ENV_STATUS.BUILDING],
    ["understanding_agent", "reading", ENV_STATUS.READING],
    ["awaiting_approval", "awaiting_approval", ENV_STATUS.AWAITING_APPROVAL],
    ["awaiting_approval", ENV_STATUS.BUILDING, ENV_STATUS.AWAITING_APPROVAL],
    ["awaiting_approval", "reading", ENV_STATUS.READING],
    ["reading_sources", "reading", ENV_STATUS.READING_SOURCES],
    ["applying_sources", "reading", ENV_STATUS.APPLYING_SOURCES],
    ["applying_sources", "applying_sources", ENV_STATUS.APPLYING_SOURCES],
    ["awaiting_approval", "reading_sources", ENV_STATUS.READING_SOURCES],
    ["awaiting_approval", "applying_sources", ENV_STATUS.APPLYING_SOURCES],
    ["awaiting_approval", "source_failed", ENV_STATUS.SOURCE_FAILED],
    ["awaiting_approval", "needs_review", ENV_STATUS.NEEDS_REVIEW],
    ["source_read_failed", "needs_input", ENV_STATUS.SOURCE_FAILED],
    ["source_needs_repair", "needs_input", ENV_STATUS.NEEDS_REVIEW],
    ["awaiting_user_input", "needs_input", ENV_STATUS.NEEDS_INPUT],
    ["awaiting_user_input", ENV_STATUS.BUILDING, ENV_STATUS.NEEDS_INPUT],
    ["completed", "completed", ENV_STATUS.READY],
  ])("stage %s with backend status %s reads %s", (stage, status, expected) => {
    expect(envStatusFor(stage, status)).toBe(expected);
  });

  it("never lets a source stage override a terminal or running status", () => {
    expect(envStatusFor("reading_sources", "failed")).toBe(ENV_STATUS.FAILED);
    expect(envStatusFor("source_read_failed", "completed")).toBe(
      ENV_STATUS.READY,
    );
    expect(envStatusFor("reading_sources", "running")).toBe(ENV_STATUS.RUNNING);
  });
});

describe("source review states in jobStatusFor, buildStatusFor and harnessEnvToRow", () => {
  it("never maps reading/failed/repair source stages to terminal failure or needs_input buildStatus", () => {
    [
      "reading_sources",
      "applying_sources",
      "source_read_failed",
      "source_needs_repair",
    ].forEach((stage) =>
      expect(buildStatusFor(stage)).toBe(BUILD_STATUS.BUILDING),
    );
  });

  it("derives reading_sources, source_failed, needs_review, and adding_sources from job metadata.source_review", () => {
    expect(
      jobStatusFor(
        { stage: "awaiting_approval" },
        { metadata: { source_review: { id: "r1", state: "reading" } } },
      ),
    ).toBe(ENV_STATUS.READING_SOURCES);
    expect(
      jobStatusFor(
        { stage: "awaiting_approval" },
        {
          metadata: {
            source_review: { id: "r1", state: "reading", applying: true },
          },
        },
      ),
    ).toBe(ENV_STATUS.APPLYING_SOURCES);
    expect(
      jobStatusFor(
        { stage: "applying_sources" },
        { metadata: {} },
      ),
    ).toBe(ENV_STATUS.APPLYING_SOURCES);
    expect(
      jobStatusFor(
        { stage: "awaiting_approval" },
        {
          metadata: {
            source_review: { id: "r1", state: "needs_repair", failed: true },
          },
        },
      ),
    ).toBe(ENV_STATUS.SOURCE_FAILED);
    expect(
      jobStatusFor(
        { stage: "awaiting_approval" },
        {
          metadata: {
            source_review: { id: "r1", state: "needs_repair", failed: false },
          },
        },
      ),
    ).toBe(ENV_STATUS.NEEDS_REVIEW);
    expect(
      jobStatusFor(
        { stage: "awaiting_source_review" },
        { metadata: { source_review: { id: "r1", state: "accepting" } } },
      ),
    ).toBe(ENV_STATUS.ADDING_SOURCES);
    expect(
      jobStatusFor(
        { stage: "awaiting_source_review" },
        { metadata: { source_review: { id: "r1", state: "ready" } } },
      ),
    ).toBe(ENV_STATUS.AWAITING_APPROVAL);
    expect(
      jobStatusFor(
        { stage: "awaiting_source_review" },
        {
          metadata: {
            design_review: { status: "approved" },
            source_review: { id: "r1", state: "ready" },
          },
        },
      ),
    ).toBe(ENV_STATUS.ADDING_SOURCES);
  });

  it("keeps Reading the agent while design_review is reading even if sources are also reading", () => {
    expect(
      jobStatusFor(
        { stage: "understanding_agent" },
        {
          metadata: {
            design_review: { status: "reading" },
            source_review: { id: "r1", state: "reading" },
          },
        },
      ),
    ).toBe(ENV_STATUS.READING);
  });

  it("sets awaitingApproval on list rows only when status is awaiting_approval", () => {
    expect(
      harnessEnvToRow({
        id: "e1",
        status: "reading",
        stage: "reading_sources",
      }),
    ).toMatchObject({
      status: ENV_STATUS.READING_SOURCES,
      awaitingApproval: false,
    });
    expect(
      harnessEnvToRow({
        id: "e1b",
        status: "applying_sources",
        stage: "applying_sources",
      }),
    ).toMatchObject({
      status: ENV_STATUS.APPLYING_SOURCES,
      awaitingApproval: false,
    });
    expect(
      harnessEnvToRow({
        id: "e2",
        status: "needs_input",
        stage: "source_read_failed",
      }),
    ).toMatchObject({
      status: ENV_STATUS.SOURCE_FAILED,
      awaitingApproval: false,
    });
    expect(
      harnessEnvToRow({
        id: "e3",
        status: "building",
        stage: "awaiting_source_review",
      }),
    ).toMatchObject({
      status: ENV_STATUS.BUILDING,
      awaitingApproval: false,
    });
    expect(
      harnessEnvToRow({
        id: "e4",
        status: "awaiting_approval",
        stage: "awaiting_source_review",
      }),
    ).toMatchObject({
      status: ENV_STATUS.AWAITING_APPROVAL,
      awaitingApproval: true,
    });
  });
});

describe("harnessEnvToRow cleanup and cancel stages", () => {
  const row = (stage, status) =>
    harnessEnvToRow({
      id: "env-1",
      name: "Support Line",
      agent_type: "voice",
      stage,
      status,
    });

  it("shows Finalizing for a build in cleanup, where the backend reports running", () => {
    expect(row("cleaning_up", "running").status).toBe(ENV_STATUS.FINALIZING);
  });

  it("shows Cancelling for a cancelling build, matching detail view parity", () => {
    const cancelling = harnessEnvToRow({
      id: "env-1",
      name: "Support Line",
      agent_type: "voice",
      stage: "cancelling",
      status: "running",
      last_updated: "2020-01-01T00:00:00Z",
    });
    expect(cancelling.status).toBe(ENV_STATUS.CANCELLING);
    expect(cancelling.staleBuild).toBe(false);

    const adaptingCancelling = harnessEnvToRow({
      id: "env-2",
      name: "Adapting Line",
      source_kind: "adaptation_run",
      agent_type: "chat",
      stage: "cancelling",
      status: "building",
    });
    expect(adaptingCancelling.status).toBe(ENV_STATUS.CANCELLING);
  });

  it("shows Cancelled for a cancelled build, where the backend reports failed", () => {
    expect(row("canceled", "failed").status).toBe(ENV_STATUS.CANCELLED);
  });

  it("keeps a real failure as Failed", () => {
    expect(row("failed", "failed").status).toBe(ENV_STATUS.FAILED);
  });

  it.each([0, 3])(
    "shows Ready, never Completed, for a built environment with %i runs",
    (runs) => {
      const built = harnessEnvToRow({
        id: "env-1",
        name: "Support Line",
        agent_type: "voice",
        stage: "completed",
        status: "completed",
        runs_count: runs,
      });
      expect(built.status).toBe(ENV_STATUS.READY);
    },
  );
});

describe("harnessEnvToRow, design columns", () => {
  const base = {
    id: "env-1",
    name: "Support Line",
    agent_type: "voice",
    status: "completed",
    stage: "completed",
  };
  const run = (over = {}) => ({
    status: "completed",
    run_number: 4,
    outcome_passed: 6,
    outcome_failed: 2,
    outcome_skipped: 5,
    // The receipt-based rate counts the skipped calls against it (6 of 13);
    // the run page's pass rate, which the list shows, does not (6 of 8).
    pass_rate: 46,
    graded_pass_rate: 75,
    ...over,
  });

  it("marks an agent the API does not send as NOT_PROVIDED", () => {
    expect(harnessEnvToRow(base).agent).toBe(NOT_PROVIDED);
  });

  it("keeps a sent-but-null agent as null", () => {
    expect(harnessEnvToRow({ ...base, agent: null }).agent).toBeNull();
  });

  it("passes the agent through", () => {
    const row = harnessEnvToRow({
      ...base,
      agent: { id: "a1", name: "Billing" },
    });
    expect(row.agent).toEqual({ id: "a1", name: "Billing" });
  });

  it("labels the environment version, or nothing without one", () => {
    expect(
      harnessEnvToRow({
        ...base,
        environment_version: { id: "v1", version_number: 3 },
      }).envVersion,
    ).toBe("v3");
    expect(harnessEnvToRow(base).envVersion).toBeNull();
    expect(
      harnessEnvToRow({ ...base, environment_version: null }).envVersion,
    ).toBeNull();
  });

  it("marks a missing last_run key as NOT_PROVIDED, and a null one as no run", () => {
    expect(harnessEnvToRow(base).lastRun).toBe(NOT_PROVIDED);
    expect(harnessEnvToRow({ ...base, last_run: null }).lastRun).toBeNull();
  });

  it("takes the last run's pass rate as its run page reads it, its number, and its lifecycle state from the API", () => {
    const row = harnessEnvToRow({ ...base, last_run: run() });
    expect(row.lastRun).toEqual({
      rate: 75,
      ordinal: 4,
      status: "completed",
      runState: "finished",
      lastCompleted: null,
    });
  });

  it("keeps a run without a rate as a run, so it never reads as not run", () => {
    expect(
      harnessEnvToRow({ ...base, last_run: run({ graded_pass_rate: null }) })
        .lastRun,
    ).toEqual({
      rate: null,
      ordinal: 4,
      status: "completed",
      runState: "finished",
      lastCompleted: null,
    });
    // An older server sends only the receipt-based rate: shown as no rate, not as the pass rate.
    const older = run();
    delete older.graded_pass_rate;
    expect(harnessEnvToRow({ ...base, last_run: older }).lastRun).toEqual({
      rate: null,
      ordinal: 4,
      status: "completed",
      runState: "finished",
      lastCompleted: null,
    });
    expect(harnessEnvToRow({ ...base, last_run: null }).lastRun).toBeNull();
  });

  it("preserves stopping, cancelled, running, and timed_out states along with last_completed_run pass rate", () => {
    const lastCompleted = run({ run_number: 2, graded_pass_rate: 80 });

    const stopping = harnessEnvToRow({
      ...base,
      last_run: run({
        run_number: 3,
        status: "cancelling",
        stop: { status: "requested" },
        graded_pass_rate: null,
      }),
      last_completed_run: lastCompleted,
    });
    expect(stopping.lastRun).toEqual({
      rate: null,
      ordinal: 3,
      status: "cancelling",
      runState: "stop_requested",
      lastCompleted: { rate: 80, ordinal: 2 },
    });

    const stopped = harnessEnvToRow({
      ...base,
      last_run: run({
        run_number: 3,
        status: "cancelled",
        stop: { status: "confirmed" },
        graded_pass_rate: null,
      }),
      last_completed_run: lastCompleted,
    });
    expect(stopped.lastRun).toEqual({
      rate: null,
      ordinal: 3,
      status: "cancelled",
      runState: "stopped",
      lastCompleted: { rate: 80, ordinal: 2 },
    });

    const cancelled = harnessEnvToRow({
      ...base,
      last_run: run({
        run_number: 3,
        status: "cancelled",
        stop: null,
        graded_pass_rate: null,
      }),
      last_completed_run: null,
    });
    expect(cancelled.lastRun).toEqual({
      rate: null,
      ordinal: 3,
      status: "cancelled",
      runState: "cancelled",
      lastCompleted: null,
    });

    const timedOut = harnessEnvToRow({
      ...base,
      last_run: run({
        run_number: 3,
        status: "failed",
        status_reason: "timed_out",
        graded_pass_rate: null,
      }),
      last_completed_run: lastCompleted,
    });
    expect(timedOut.lastRun).toEqual({
      rate: null,
      ordinal: 3,
      status: "failed",
      runState: "timed_out",
      lastCompleted: { rate: 80, ordinal: 2 },
    });
  });
});

describe("automatic adaptations in the environment list", () => {
  it.each([
    "awaiting_approval",
    "awaiting_source_review",
    "finalizing",
    "completed",
  ])("keeps %s in Adapting until dispatch", (stage) => {
    expect(
      harnessEnvToRow({
        id: "job",
        source_kind: "adaptation_run",
        status: "building",
        stage,
      }),
    ).toMatchObject({
      adapting: true,
      status: "building",
      awaitingApproval: false,
    });
  });
  it("preserves cancellation and reports a launch failure as failed", () => {
    expect(
      harnessEnvToRow({
        source_kind: "adaptation_run",
        status: "failed",
        stage: "completed",
      }).status,
    ).toBe("failed");
    expect(
      harnessEnvToRow({
        source_kind: "adaptation_run",
        status: "failed",
        stage: "canceled",
      }).status,
    ).toBe("cancelled");
  });
});
