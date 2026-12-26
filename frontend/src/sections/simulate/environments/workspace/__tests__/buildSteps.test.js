import { describe, expect, it } from "vitest";
import {
  buildStartTime,
  designBuildStep,
  designStartTime,
  keptLine,
  landedOf,
  phaseRows,
  spentLine,
  stepOfStage,
  stopCase,
  stopSentence,
  stoppedStep,
  stoppingStep,
  tabWaits,
} from "../buildSteps";

describe("stepOfStage", () => {
  it("numbers stages in the order the build runs them", () => {
    expect(
      [
        "generating_environment",
        "generating_scenarios",
        "validating_environment",
        "validating_scenarios",
        "connecting_agent",
      ].map((stage) => stepOfStage(stage).no),
    ).toEqual([2, 5, 6, 7, 8]);
  });

  it("starts a build that reads the agent at step 1 and an approved one at step 2", () => {
    expect(stepOfStage("queued").no).toBe(1);
    expect(stepOfStage("queued", { readsAgent: false }).no).toBe(2);
    expect(
      stepOfStage("awaiting_source_review", { readsAgent: false }).no,
    ).toBe(2);
    expect(
      stepOfStage("source_review_dispatch_pending", { readsAgent: false }).no,
    ).toBe(2);
  });

  it("gives the release checks and finalizing a step", () => {
    expect(
      [
        "running",
        "grading",
        "finalizing",
        "uploading_artifacts",
        "cleaning_up",
      ].map((stage) => stepOfStage(stage).no),
    ).toEqual([9, 10, 11, 11, 12]);
  });
});

describe("stoppedStep", () => {
  it("shows the field-specific reason when reading the job failed", () => {
    const failure = {
      code: "reading_job_invalid",
      stage: "understanding_agent",
      person_message:
        "Check the LiveKit agent name and prompt (agent: value_error).",
    };
    const status = { stage: "failed", failure };
    // With an approved design the stop lands on the environment step, where
    // only the field-specific branch shows the person message.
    expect(
      stopSentence(status, stoppedStep(status, { designApproved: true })),
    ).toBe(failure.person_message);
  });

  it("names the stage a failure records", () => {
    const step = stoppedStep({
      stage: "failed",
      failure: { stage: "validating_environment" },
    });
    expect(step.label).toBe("Validating environment");
  });

  it("places a cancel by what the build already produced", () => {
    const step = stoppedStep(
      { stage: "canceled" },
      { outputs: [{ kind: "contract" }, { kind: "environment" }] },
    );
    expect(step.label).toBe("Generating scenarios");
  });

  const hold = {
    agent_check_hold: { agent_version_id: "v2", version_label: "v2" },
  };

  it("says a build stopped while held never started, and runs no phase", () => {
    const step = stoppedStep({ stage: "canceled" }, { metadata: hold });
    expect(step.held).toBe("canceled");
    const rows = phaseRows(step, { stopped: true, readsAgent: true });
    expect(rows[0]).toMatchObject({
      state: "stopped",
      note: "Stopped before it started, while the agent version was being checked",
    });
    expect(rows.slice(1).map((row) => row.note)).toEqual(
      rows.slice(1).map(() => "Not run"),
    );
    const waits = Object.values(tabWaits(step, { stopped: true }));
    expect(waits.length).toBeGreaterThan(0);
    waits.forEach((wait) => expect(wait.held).toBe(true));
  });

  it("says a build whose held check failed never started", () => {
    const step = stoppedStep({
      stage: "failed",
      failure: {
        stage: "waiting_for_agent_check",
        code: "credentials_rejected",
      },
    });
    expect(step.held).toBe("failed");
    expect(phaseRows(step, { stopped: true, readsAgent: true })[0].note).toBe(
      "Never started: the agent version failed its check",
    );
  });

  it("places a cancel after the hold was released as before", () => {
    const step = stoppedStep(
      { stage: "canceled" },
      { outputs: [{ kind: "contract" }], metadata: {} },
    );
    expect(step.held).toBeUndefined();
    expect(step.label).toBe("Generating environment");
  });
});

describe("buildStartTime", () => {
  const events = [{ emitted_at: "2026-11-25T09:00:00Z" }];
  const approvedAt = "2026-11-25T08:00:00Z";
  const attempt = "2026-11-25T10:00:00Z";

  it("counts from the current attempt once it has left the queue", () => {
    expect(
      buildStartTime(
        { stage: "generating_environment", attempt_started_at: attempt },
        { events, approvedAt },
      ),
    ).toBe(attempt);
  });

  it("times a later attempt from its own start, and not while it queues", () => {
    const retry = { attempt: 2, attempt_started_at: attempt };
    expect(
      buildStartTime(
        { ...retry, stage: "generating_environment" },
        { events, approvedAt },
      ),
    ).toBe(attempt);
    expect(
      buildStartTime({ ...retry, stage: "queued" }, { events, approvedAt }),
    ).toBeNull();
  });

  it("ignores the attempt while queued, when it can still be the last one", () => {
    expect(
      buildStartTime(
        { stage: "queued", attempt_started_at: attempt },
        { events, approvedAt },
      ),
    ).toBe(approvedAt);
    expect(buildStartTime({ stage: "queued" }, { events })).toBe(
      events[0].emitted_at,
    );
  });
});

describe("stoppingStep", () => {
  const event = (type, stage) => ({ type, payload: { stage } });

  it("places a stop at the last step the build reached, not at the cleanup", () => {
    const step = stoppingStep({
      events: [
        event("stage.started", "environment"),
        event("stage.completed", "environment"),
        event("stage.started", "scenarios"),
        event("stage.started", "cleaning_up"),
      ],
      designApproved: true,
    });
    expect(step.label).toBe("Generating scenarios");
  });

  it("falls back to what the build produced when no stage started", () => {
    const step = stoppingStep({
      outputs: [{ kind: "contract" }, { kind: "environment" }],
      designApproved: true,
    });
    expect(step.label).toBe("Generating scenarios");
  });
});

describe("phaseRows", () => {
  it("says stopping at the step reached and counts no steps of it done", () => {
    const rows = phaseRows(stepOfStage("connecting_agent"), {
      stopping: true,
    });
    expect(rows.map((row) => [row.id, row.state, row.note])).toEqual([
      ["world", "done", "Done"],
      ["scenarios", "done", "Done"],
      ["checks", "now", "Stopping at Connecting agent"],
    ]);
  });

  it("keeps finished phases, stops at one and leaves the rest not run", () => {
    const rows = phaseRows(stepOfStage("validating_environment"), {
      stopped: true,
      kept: true,
      counts: { tools: 3, tables: 2 },
    });
    expect(rows.map((row) => [row.label, row.state, row.note])).toEqual([
      ["Writing the world", "done", "Kept · 3 tools · 2 tables"],
      [
        "Writing and checking scenarios",
        "stopped",
        "Stopped at Validating environment · 1 of 3 steps done",
      ],
      ["Running the release checks", "next", "Not run"],
    ]);
  });

  it("calls a finished phase done, not kept, when a retry starts over", () => {
    const rows = phaseRows(stepOfStage("connecting_agent"), {
      stopped: true,
      counts: { tools: 3 },
    });
    expect(rows.find((row) => row.id === "world").note).toBe("Done · 3 tools");
  });

  it("leaves out the step count while no step of the phase is done", () => {
    const rows = phaseRows(stepOfStage("generating_scenarios"));
    expect(rows.find((row) => row.id === "scenarios").note).toBe(
      "Now: Generating scenarios",
    );
  });
});

describe("a design build", () => {
  const built = (...tools) => ({
    events: tools.map((tool) => ({ kind: "tool_result", payload: { tool } })),
  });

  it("steps through the design as its tools succeed", () => {
    expect(
      [
        built(),
        built("mcp__world__create_schema"),
        built("create_schema", "save_world"),
        built("save_world", "check_design"),
        built("save_world", "check_design", "finish_design"),
      ].map((conversation) => designBuildStep(conversation).label),
    ).toEqual([
      "Preparing your design",
      "Building the world, tools and rules",
      "Writing and proving scenarios",
      "Sealing your environment",
      "Sealing your environment",
    ]);
  });

  it("counts a copy's first world edit as the approval, and a later step as the earlier ones", () => {
    expect(designBuildStep(built("change_tool")).no).toBe(2);
    expect(designBuildStep(built("check_design")).no).toBe(4);
  });

  it("starts a continued design past its approval, and past the world once it works on scenarios", () => {
    expect(designBuildStep({ events: [] }, { resumed: true }).no).toBe(2);
    const failedCheck = {
      kind: "tool_result",
      payload: { tool: "check_design", is_error: true },
    };
    expect(designBuildStep({ events: [failedCheck] }).no).toBe(3);
  });

  it("starts its clock when the first build tool succeeds, not when the chat opened", () => {
    const events = [
      {
        kind: "tool_result",
        payload: { tool: "read_source" },
        emitted_at: "t1",
      },
      {
        kind: "tool_result",
        payload: { tool: "create_schema" },
        emitted_at: "t2",
      },
    ];
    expect(designStartTime({ events })).toBe("t2");
    expect(designStartTime({ events: events.slice(0, 1) })).toBeNull();
  });

  it("shows its own phases, with no agent to read or release checks to run", () => {
    const step = designBuildStep(built("save_world"));
    expect(
      phaseRows(step).map((row) => [row.label, row.range, row.state]),
    ).toEqual([
      ["Writing the world", "Steps 1–2", "done"],
      ["Writing and checking scenarios", "Step 3", "now"],
      ["Sealing your environment", "Step 4", "next"],
    ]);
    expect(
      Object.keys(
        tabWaits(step, { landed: { contract: true, versions: false } }),
      ),
    ).toEqual(["actors", "scenarios", "evals", "versions"]);
  });
});

describe("the stopped build's words", () => {
  it.each(["validating_environment", "building_environment"])(
    "names the blocked website and setting during %s",
    (stage) => {
      const step = stepOfStage(stage);
      const failure = {
        domain: "agent",
        stage,
        code: "egress_blocked",
        details: { blocked_hosts: ["API.Example.com.", "not a host"] },
      };
      expect(stopSentence({ stage: "failed", failure }, step)).toBe(
        "The environment blocked the request to api.example.com. Only approved websites are allowed. To allow access, add this website to Additional egress domains (security.allowed_egress_domains).",
      );
      const message = "Access to api.example.com was blocked.";
      const status = { failure: { ...failure, person_message: message } };
      expect(stopSentence(status, step)).toBe(message);
    },
  );

  it("recognizes a blocked website from the validation cause alone", () => {
    const failure = {
      code: "authoring_runtime_validation_failed",
      cause: "egress_blocked",
    };
    const step = stepOfStage("validating_environment");
    expect(stopSentence({ failure }, step)).toContain(
      "Additional egress domains",
    );
  });

  it("names the tool that failed certification", () => {
    const status = {
      stage: "failed",
      failure: {
        domain: "environment",
        stage: "validating_environment",
        message: "Tool contract certification rejected: estimate_eta",
      },
    };
    expect(stopSentence(status, stoppedStep(status))).toBe(
      "estimate_eta didn't answer truthfully, so the world wasn't finished.",
    );
  });

  it("says why the agent couldn't be read", () => {
    const failed = (failure) => ({
      stage: "failed",
      failure: { stage: "understanding_agent", ...failure },
    });
    const told = failed({
      person_message: "Vapi refused this API key; check the key and try again",
      message: "provider_key_rejected",
    });
    expect(stopCase(told, stoppedStep(told))).toBe("agent");
    expect(stopSentence(told, stoppedStep(told))).toBe(
      "Vapi refused this API key; check the key and try again",
    );
    const raw = failed({ message: "Retell has no agent with this ID" });
    expect(stopSentence(raw, stoppedStep(raw))).toBe(
      "Couldn't read the agent.",
    );
    const bare = failed({});
    expect(stopSentence(bare, stoppedStep(bare))).toBe(
      "Couldn't read the agent.",
    );
  });

  it("prefers status.public_failure over status.failure", () => {
    const status = {
      stage: "failed",
      public_failure: {
        attribution: "outside_scope",
        code: "language_unsupported",
        title: "This agent isn't supported yet",
        message:
          "We can build Python and Node.js agents; this repo is Go. Changing the repo won't fix this today.",
        actions: ["contact_support"],
        incident_ref: null,
        charge_waived: false,
        retryable: false,
      },
      failure: {
        stage: "understanding_agent",
        domain: "agent",
        message: "Traceback: fi.alk.harness sk-ant-api03-1234567890abcdefghij",
      },
    };
    const step = stoppedStep(status);
    expect(stopCase(status, step)).toBe("outside_scope");
    expect(stopSentence(status, step)).toBe(status.public_failure.message);
  });

  it("never renders raw failure.message even when it contains tracebacks or secrets", () => {
    const leakyMessage =
      "Traceback (most recent call last): File /work/source/app.py sk-ant-api03-1234567890abcdefghij";
    for (const stage of [
      "understanding_agent",
      "generating_environment",
      "validating_environment",
      "generating_scenarios",
      "connecting_agent",
      "grading",
    ]) {
      const status = {
        stage: "failed",
        failure: {
          stage,
          domain: "agent",
          message: leakyMessage,
        },
      };
      const sentence = stopSentence(status, stoppedStep(status));
      expect(sentence).not.toContain("Traceback");
      expect(sentence).not.toContain("sk-ant-api03");
      expect(sentence).not.toContain("/work/source");
      expect(sentence).toBeTruthy();
    }
  });

  it("still blames us for an infrastructure stop while reading the agent", () => {
    const status = {
      stage: "failed",
      failure: { stage: "understanding_agent", domain: "infrastructure" },
    };
    expect(stopCase(status, stoppedStep(status))).toBe("ours");
  });

  it("tells an unreachable agent from another release-check stop", () => {
    const connecting = stepOfStage("connecting_agent");
    const grading = stepOfStage("grading");
    expect(stopCase({ stage: "failed", failure: {} }, connecting)).toBe(
      "checks",
    );
    expect(stopCase({ stage: "failed", failure: {} }, grading)).toBe(
      "checksOther",
    );
  });

  it("keeps the world and scenarios only when a retry starts at the checks", () => {
    const step = stepOfStage("connecting_agent");
    const checks = { retryFrom: "checks" };
    expect(keptLine(step, { tables: 2, scenarios: 3 }, checks)).toBe(
      "The world and its 2 tables are kept, and its 3 scenarios too.",
    );
    expect(keptLine(step, { tools: 3 }, checks)).toBe(
      "The world and its 3 tools are kept.",
    );
    expect(keptLine(step, { tools: 0 }, checks)).toBe("The world is kept.");
  });

  it("keeps only the design when a retry starts over", () => {
    const step = stepOfStage("connecting_agent");
    const counts = { tables: 2, scenarios: 3 };
    expect(
      keptLine(step, counts, { designApproved: true, retryFrom: "start" }),
    ).toBe("Your design is kept.");
    expect(keptLine(step, counts, { retryFrom: "start" })).toBe("");
    expect(keptLine(stepOfStage("generating_environment"))).toBe("");
  });
});

// consumption.ai_credits is in cents (harness_usage.rated_run_cost takes 100 a dollar).
describe("spentLine", () => {
  it("says what a stopped build cost in $1 credits, as the run dialog counts them", () => {
    expect(spentLine(130)).toBe("Spent 1.3 credits before it stopped.");
    expect(spentLine(100)).toBe("Spent 1 credit before it stopped.");
    expect(spentLine(0.4)).toBe("Spent 0.004 credits before it stopped.");
  });

  it("says nothing without a cost", () => {
    expect(spentLine(0)).toBe("");
    expect(spentLine(null)).toBe("");
    expect(spentLine(undefined)).toBe("");
  });
});

describe("tabWaits", () => {
  it("holds each tab until the build has written its part", () => {
    expect(Object.keys(tabWaits(stepOfStage("generating_scenarios")))).toEqual([
      "actors",
      "scenarios",
      "evals",
    ]);
    expect(tabWaits(stepOfStage("connecting_agent"))).toEqual({});
  });

  it("holds the contract tab until the contract has landed, even past its step", () => {
    const step = stepOfStage("generating_environment", { readsAgent: false });
    const waits = tabWaits(step, { landed: { contract: false } });
    expect(waits.contract).toMatchObject({ now: true, step: step.label });
    expect(tabWaits(step, { landed: { contract: true } }).contract).toBe(
      undefined,
    );
  });

  it("holds World & tools past its step until the world's tables land", () => {
    const step = stepOfStage("generating_scenarios");
    const codeAgent = { agentMode: "environment_backed", stores: [] };
    expect(
      tabWaits(step, { landed: landedOf(codeAgent, step) }).world,
    ).toMatchObject({ now: true });
    const seeded = {
      ...codeAgent,
      stores: [{ tables: [{ name: "orders", rows: 4 }] }],
    };
    expect(tabWaits(step, { landed: landedOf(seeded, step) }).world).toBe(
      undefined,
    );
    const validated = stepOfStage("validating_scenarios");
    expect(
      tabWaits(validated, { landed: landedOf(codeAgent, validated) }).world,
    ).toBe(undefined);
  });

  it("never holds World & tools for a connect-only agent past its step", () => {
    const step = stepOfStage("generating_scenarios");
    const hosted = {
      agentMode: "connect_only",
      stores: [{ tables: [{ name: "harness_calls", internal: true }] }],
    };
    expect(tabWaits(step, { landed: landedOf(hosted, step) }).world).toBe(
      undefined,
    );
  });

  it("does not count the harness's own tables as the world", () => {
    const step = stepOfStage("generating_scenarios");
    const env = {
      agentMode: "environment_backed",
      stores: [{ tables: [{ name: "harness_calls", internal: true }] }],
    };
    expect(landedOf(env, step).world).toBe(false);
  });

  it("shows the stopped note on World & tools for a build stopped before the world was sealed", () => {
    const step = stepOfStage("validating_environment");
    const waits = tabWaits(step, {
      stopped: true,
      reason: "It stopped.",
      landed: landedOf({ agentMode: "environment_backed" }, step),
    });
    expect(waits.world).toMatchObject({ stopped: true, now: false });
  });

  it("holds Versions until the build saves a version", () => {
    const step = stepOfStage("generating_scenarios");
    expect(
      tabWaits(step, { landed: landedOf({}, step, { versions: false }) })
        .versions,
    ).toMatchObject({ phase: "Running the release checks", now: false });
    expect(
      tabWaits(step, { landed: landedOf({}, step, { versions: true }) })
        .versions,
    ).toBe(undefined);
    expect(tabWaits(step).versions).toBe(undefined);
  });

  it("uses person_message instead of the untruthful-tool banner for agent failures during validating_environment", () => {
    const step = stepOfStage("validating_environment");
    const status = {
      stage: "failed",
      failure: {
        code: "authoring_runtime_validation_failed",
        cause: "chat_target_failed",
        person_message:
          "Stopped: your agent started but returned no reply to the test message.",
      },
    };
    expect(stopSentence(status, step)).toBe(
      "Stopped: your agent started but returned no reply to the test message.",
    );
  });

  it("renders tool_not_bound wording instead of worldCheck during validating_environment", () => {
    const step = stepOfStage("validating_environment");
    const withPersonMessage = {
      stage: "failed",
      failure: {
        code: "authoring_runtime_validation_failed",
        cause: "tool_not_bound",
        person_message:
          "We couldn't connect your agent's tools to the test world. verify_requester: factory-created",
      },
    };
    expect(stopSentence(withPersonMessage, step)).toBe(
      withPersonMessage.failure.person_message,
    );
    expect(stopSentence(withPersonMessage, step)).not.toContain(
      "didn't answer truthfully",
    );

    const withoutPersonMessage = {
      stage: "failed",
      failure: {
        code: "authoring_runtime_validation_failed",
        cause: "tool_not_bound",
      },
    };
    const fallback = stopSentence(withoutPersonMessage, step);
    expect(fallback).toContain("connect your agent's tools to the test world");
    expect(fallback).not.toContain("didn't answer truthfully");
  });
});
