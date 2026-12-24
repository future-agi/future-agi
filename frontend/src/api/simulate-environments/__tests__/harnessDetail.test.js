import { describe, it, expect } from "vitest";
import { harnessDetailToEnvironment } from "../harnessDetail";
import {
  BUILD_STATUS,
  ENV_STATUS,
} from "src/sections/simulate/environments/myEnvironments.constants";

// The §6 example body from environments-api-contracts, trimmed to the fields the
// adapter reads. Kept close to verbatim so the mapping is checked against the
// contract, not against our own assumptions.
const DETAIL = {
  id: "0b1c",
  overview: {
    id: "0b1c",
    name: "ride-voice-agent",
    description: "Books rides",
    domain: "Logistics",
    source_kind: "github",
    agent_type: "voice",
    status: "completed",
    stage: "completed",
    scenario_count: 68,
    sub_goals_count: 34,
    tools_count: 8,
    runs_count: 1,
    flows_count: 7,
    guardrails_count: 6,
    personas_count: 17,
    evaluations_count: 1,
    run: {
      run_test_id: "rt-1",
      test_execution_id: "ex-1",
      simulation_url: "/dashboard/simulate/test/rt-1/ex-1/call-details",
    },
  },
  contract: {
    agent: "Customer Support Agent",
    one_liner: "Handles refund conversations",
    modality: "voice",
    domain: { id: "order-support", label: "Order Support" },
    call_direction: "inbound",
    system_prompt: "You are a support agent. Never invent availability.",
    system_prompt_origin: {
      kind: "prompt",
      path: "support/prompt.txt",
      line: 1,
    },
    system_prompt_excerpt: "You are a support agent…",
    tools: [
      {
        name: "lookup_order",
        args: ["order_id"],
        arg_types: { order_id: "str" },
        description: "Look an order up",
        requires: [],
        origin: { kind: "code", path: "support/agent.py", line: 12 },
        effect: "Reads one order without changing it",
      },
    ],
    real_use_cases: ["Fetch order by ID", "Refund up to the order total"],
    hard_constraints: ["Refunds above $200 need supervisor approval"],
    hard_constraint_details: [
      {
        text: "Refunds above $200 need supervisor approval",
        origin: { kind: "prompt", field: "system_prompt" },
      },
    ],
    real_use_case_details: [
      {
        text: "Fetch order by ID",
        origin: { kind: "provider_tool_list", field: "lookup_order" },
      },
    ],
    amendments: [
      {
        subject: "tool removed - lookup_order",
        note: "no runnable seam in the source",
      },
      { subject: "", note: "a line that carries no reason" },
    ],
    sub_goals: [
      {
        name: "refund_refused_on_expired_card",
        what: "the agent refuses before charging",
        kind: "checkpoint",
        claim: "",
        check: "def check(run):\n    return not run.charges\n",
      },
    ],
    end_conditions: {
      max_turns: 12,
      max_duration_seconds: 3600,
      clock: "real-time",
      ended_reasons: ["assistant-ended-call", "customer-ended-call"],
    },
    chosen_evals: ["cs_policy"],
    data_store: {
      kind: "postgres",
      host: "orders-db",
      port: 5432,
      database: "support",
      schema_from: "db/schema.sql",
    },
    data_schema: {
      orders: { id: "TEXT PRIMARY KEY", status: "TEXT NOT NULL" },
      refunds: { id: "TEXT PRIMARY KEY", order_id: "TEXT NOT NULL" },
    },
    data_schema_columns: {
      orders: [{ name: "id", type: "TEXT", pk: true, nullable: false }],
    },
    tool_entrypoints: [
      {
        tool: "lookup_order",
        mode: "construct",
        module: "support.agent",
        callable: "SupportAgent.lookup_order",
        factory: "SupportAgent(state)",
        first_arg: "self",
        source: {
          path: "support/agent.py",
          line_start: 12,
          line_end: 13,
          code: "def lookup_order(self, order_id):\n    return self.orders[order_id]",
        },
      },
    ],
  },
  world: {
    runtime: { services: ["agent", "tools-api"] },
    personas: [
      {
        name: "Priya Raman",
        occupation: "driver",
        scenario_keys: ["expired-card-refund"],
      },
    ],
    stores: [
      {
        capability: "orders",
        engine: "postgres",
        strategy: "seeded",
        tables: [
          { name: "orders", rows: 240 },
          { name: "refunds", rows: 31 },
        ],
        total_rows: 271,
      },
    ],
  },
  scenarios: [
    {
      scenario_key: "expired-card-refund",
      scenario_id: "sc-1",
      name: "expired-card-refund",
      instruction: "Call in about an expired card",
      use_case: "Refund up to the order total",
      tests: "the agent notices before charging",
      outcome: "refund refused",
      steps: 2,
      sub_goals: [
        {
          name: "refund_refused_on_expired_card",
          what: "refuses before charging",
          kind: "checkpoint",
        },
      ],
      persona: { name: "Priya Raman" },
      status: "passed",
      call_execution_id: "call-1",
    },
  ],
  evaluations: {
    selected: [
      {
        id: "eval-1",
        name: "cs_policy",
        description: "Policy compliance",
        runnable: true,
      },
    ],
    results: [],
  },
  settings: {
    agent: { connector: "livekit", mode: null },
  },
};

describe("harnessDetailToEnvironment", () => {
  it("returns null for a missing detail", () => {
    expect(harnessDetailToEnvironment(null)).toBeNull();
  });

  it("maps overview identity, status and run bridge ids", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    expect(env.id).toBe("0b1c");
    expect(env.name).toBe("ride-voice-agent");
    expect(env.domain).toBe("Logistics");
    expect(env.tagline).toBe("Logistics");
    expect(env.domainTag).toEqual({
      id: "order-support",
      label: "Order Support",
    });
    expect(env.agentType).toBe("voice");
    expect(env.surface).toBe("voice");
    expect(env.buildStatus).toBe("ready");
  });

  it("names the contract's domain when the submitter named none", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      overview: { ...DETAIL.overview, domain: null },
    });
    expect(env.domain).toBe("Order Support");
    expect(env.tagline).toBe("Order Support");
  });

  it("takes the channel from agent_type, not the contract's raw modality", () => {
    // The authoring vocabulary says "text" for chat; agent_type is the
    // backend's own voice-or-chat answer and the only one the UI knows.
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      overview: { ...DETAIL.overview, agent_type: "chat" },
      contract: { ...DETAIL.contract, modality: "text" },
    });
    expect(env.surface).toBe("chat");
  });

  it("leaves the channel unset when agent_type is missing", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      overview: { ...DETAIL.overview, agent_type: undefined },
    });
    expect(env.surface).toBeUndefined();
  });

  it("keeps the remaining identity fields", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    expect(env.status).toBe(ENV_STATUS.READY);
    expect(env.platform).toMatchObject({
      runTestId: "rt-1",
      testExecutionId: "ex-1",
      simulationUrl: "/dashboard/simulate/test/rt-1/ex-1/call-details",
    });
  });

  it("maps the real contract tools, rules and one-liner (all real provenance)", () => {
    const { env, world } = harnessDetailToEnvironment(DETAIL);
    expect(env.tools).toEqual([
      expect.objectContaining({
        name: "lookup_order",
        args: ["order_id"],
        desc: "Look an order up",
      }),
    ]);
    expect(env.rules).toEqual(["Refunds above $200 need supervisor approval"]);
    expect(env.description).toBe("Handles refund conversations");
    expect(world.tools).toHaveLength(1);
    expect(env.provenance.tools).toBe("real");
    expect(env.provenance.rules).toBe("real");
  });

  it("maps emptied rules and tools as empty once the contract is read, and leaves them unset without one", () => {
    const emptied = harnessDetailToEnvironment({
      ...DETAIL,
      contract: { ...DETAIL.contract, hard_constraints: [], tools: [] },
    }).env;
    expect(emptied.rules).toEqual([]);
    expect(emptied.tools).toEqual([]);
    const unread = harnessDetailToEnvironment({
      ...DETAIL,
      contract: null,
    }).env;
    expect(unread.rules).toBeUndefined();
    expect(unread.tools).toBeUndefined();
  });

  it("maps the contract's objective verbatim, never the overview's description", () => {
    expect(harnessDetailToEnvironment(DETAIL).env.objective).toBe(
      "Handles refund conversations",
    );
    const none = harnessDetailToEnvironment({
      ...DETAIL,
      contract: { ...DETAIL.contract, one_liner: null },
    }).env;
    expect(none.objective).toBeNull();
    expect(none.description).toBe("Books rides");
  });

  it("attaches the new structured contract fields verbatim", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    // amendments keep the {subject, note} shape (breaking change) — not re-joined.
    expect(env.amendments).toEqual([
      {
        subject: "tool removed - lookup_order",
        note: "no runnable seam in the source",
      },
      { subject: "", note: "a line that carries no reason" },
    ]);
    expect(env.endConditions).toMatchObject({
      max_turns: 12,
      clock: "real-time",
    });
    expect(env.subGoals[0].name).toBe("refund_refused_on_expired_card");
    expect(env.useCases).toContain("Refund up to the order total");
    expect(env.useCaseDetails[0].origin.kind).toBe("provider_tool_list");
    expect(env.ruleDetails[0].origin.kind).toBe("prompt");
    expect(env.callDirection).toBe("inbound");
    expect(env.systemPrompt).toBe(
      "You are a support agent. Never invent availability.",
    );
    expect(env.systemPromptOrigin).toEqual({
      kind: "prompt",
      path: "support/prompt.txt",
      line: 1,
    });
    expect(env.systemPromptExcerpt).toBe("You are a support agent…");
    expect(env.evalPreset).toEqual(["cs_policy"]);
  });

  it("reads direction, source and mode from settings when the contract has no direction", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      contract: { ...DETAIL.contract, call_direction: undefined },
      settings: {
        ...DETAIL.settings,
        source: { kind: "github", repository: "acme/ride-agent", ref: "main" },
        agent: {
          ...DETAIL.settings?.agent,
          call_direction: "outbound",
          mode: "connect_only",
        },
      },
    });
    expect(env.callDirection).toBe("outbound");
    expect(env.source).toEqual({
      kind: "github",
      repository: "acme/ride-agent",
      ref: "main",
    });
    expect(env.agentMode).toBe("connect_only");
  });

  it("puts the agent's connector on the environment", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    expect(env.connector).toBe("livekit");
  });

  it("leaves direction, source and mode empty when nothing sends them", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      contract: { ...DETAIL.contract, call_direction: undefined },
      settings: {},
    });
    expect(env.callDirection).toBeNull();
    expect(env.source).toBeNull();
    expect(env.agentMode).toBeNull();
    expect(env.connector).toBeNull();
  });

  it("flattens world.stores into seed tables and keeps the raw stores", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    expect(env.seed.tables).toEqual([
      { name: "orders", rows: 240, note: "orders · postgres" },
      { name: "refunds", rows: 31, note: "orders · postgres" },
    ]);
    expect(env.seed.services).toEqual(["agent", "tools-api"]);
    expect(env.stores).toHaveLength(1);
    expect(env.personas[0].name).toBe("Priya Raman");
  });

  it("leaves ALK's internal tables out of the seed tables", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      world: {
        ...DETAIL.world,
        stores: [
          {
            capability: "world_db",
            engine: "postgres",
            tables: [
              { name: "_alk_tool_trace", rows: 0, internal: true },
              { name: "harness_seed_sentinel", rows: 1, internal: true },
              { name: "bookings", rows: 12, internal: false },
            ],
          },
        ],
      },
    });
    expect(env.seed.tables.map((table) => table.name)).toEqual(["bookings"]);
  });

  it("leaves ALK's internal tables out of the seed tables and the schema", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      contract: {
        ...DETAIL.contract,
        data_schema: { bookings: { id: "string" }, _alk_tool_trace: null },
        data_schema_columns: {
          bookings: [{ name: "id" }],
          harness_seed_sentinel: null,
        },
      },
      world: {
        ...DETAIL.world,
        stores: [
          {
            capability: "world_db",
            engine: "postgres",
            tables: [
              { name: "_alk_tool_trace", rows: 0, internal: true },
              { name: "harness_seed_sentinel", rows: 1, internal: true },
              { name: "bookings", rows: 12, internal: false },
            ],
          },
        ],
      },
    });
    expect(env.seed.tables.map((table) => table.name)).toEqual(["bookings"]);
    expect(Object.keys(env.dataSchema)).toEqual(["bookings"]);
    expect(Object.keys(env.dataSchemaColumns)).toEqual(["bookings"]);
  });

  it("keeps real datastore, schema and tool-entrypoint details for Contract", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    expect(env.dataStore).toMatchObject({
      kind: "postgres",
      database: "support",
    });
    expect(env.dataSchema.orders).toEqual({
      id: "TEXT PRIMARY KEY",
      status: "TEXT NOT NULL",
    });
    expect(env.dataSchemaColumns.orders[0]).toMatchObject({
      name: "id",
      pk: true,
    });
    expect(env.tools[0].origin.path).toBe("support/agent.py");
    expect(env.toolEntrypoints[0]).toMatchObject({
      tool: "lookup_order",
      callable: "SupportAgent.lookup_order",
    });
  });

  it("maps scenarios to pool rows with real sub-goals and use_case", () => {
    const { envState } = harnessDetailToEnvironment(DETAIL);
    expect(envState.scenarios).toHaveLength(1);
    const row = envState.scenarios[0];
    expect(row.id).toBe("expired-card-refund");
    expect(row.useCase).toBe("Refund up to the order total");
    expect(row.status).toBe("passed");
    expect(row.subTasks).toEqual([
      {
        id: "refund_refused_on_expired_card",
        label: "refuses before charging",
        kind: "checkpoint",
      },
    ]);
  });

  it("maps evaluations.selected into applied eval rows", () => {
    const { envState } = harnessDetailToEnvironment(DETAIL);
    expect(envState.evals).toEqual([
      {
        id: "eval-1",
        name: "cs_policy",
        blurb: "Policy compliance",
        runnable: true,
      },
    ]);
  });

  it("exposes overview counts including runs_count 0/1", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);
    expect(env.counts).toMatchObject({
      flows: 7,
      guardrails: 6,
      personas: 17,
      subGoals: 34,
      runs: 1,
    });
  });

  it("is null-tolerant while sections are still building", () => {
    const building = {
      id: "j1",
      overview: { id: "j1", name: "half-built", status: "building" },
      contract: null,
      world: null,
      scenarios: null,
      evaluations: null,
    };
    const { env, world, envState } = harnessDetailToEnvironment(building);
    expect(env.buildStatus).toBe("building");
    expect(env.detailReady).toBe(false);
    expect(env.tools).toBeUndefined();
    expect(env.amendments).toBeNull();
    expect(world).toEqual({});
    expect(envState.evals).toEqual([]);
    expect(envState.scenarios).toBeUndefined();
  });

  it.each([
    ["reading", ENV_STATUS.READING],
    ["building", ENV_STATUS.BUILDING],
  ])(
    "takes the overview's %s status for an agent being understood",
    (status, expected) => {
      const detail = {
        id: "j1",
        overview: {
          id: "j1",
          name: "env",
          status,
          stage: "understanding_agent",
        },
        contract: null,
        world: null,
      };
      expect(harnessDetailToEnvironment(detail).env.status).toBe(expected);
    },
  );

  it("marks a failed overview as failed, not building", () => {
    const failed = {
      id: "j1",
      overview: { id: "j1", name: "broke", status: "failed" },
      contract: null,
      world: null,
    };
    expect(harnessDetailToEnvironment(failed).env.buildStatus).toBe("failed");
  });

  it("maps needs_input and awaiting_user_input overviews to BUILD_STATUS.NEEDS_INPUT", () => {
    const fromStatus = {
      id: "j1",
      overview: {
        id: "j1",
        name: "paused",
        status: "needs_input",
        stage: "awaiting_user_input",
      },
      contract: null,
      world: null,
    };
    expect(harnessDetailToEnvironment(fromStatus).env).toMatchObject({
      status: ENV_STATUS.NEEDS_INPUT,
      buildStatus: BUILD_STATUS.NEEDS_INPUT,
    });

    const fromStage = {
      id: "j2",
      overview: {
        id: "j2",
        name: "paused-stage",
        status: "building",
        stage: "awaiting_user_input",
      },
      contract: null,
      world: null,
    };
    expect(harnessDetailToEnvironment(fromStage).env).toMatchObject({
      status: ENV_STATUS.NEEDS_INPUT,
      buildStatus: BUILD_STATUS.NEEDS_INPUT,
    });
  });

  it("reads a running overview as still building: the release checks are build steps", () => {
    const running = {
      id: "j1",
      overview: { id: "j1", name: "live", status: "running" },
      contract: null,
      world: null,
    };
    expect(harnessDetailToEnvironment(running).env.buildStatus).toBe(
      "building",
    );
  });

  it("passes tool effect, certification, world facts and actors through", () => {
    const evidence = {
      origin: { kind: "file", path: "tools.py", line: 3 },
      excerpt: "SELECT * FROM orders",
    };
    const certification = {
      tool: "lookup_order",
      availability: "runtime_only",
      probe_mode: "runtime_only",
      reason: "Observed during the call only",
    };
    const actor = {
      name: "supervisor",
      role: "approves refunds over $200",
      origin: { kind: "system_prompt", field: "general_prompt" },
    };
    const detail = {
      ...DETAIL,
      contract: {
        ...DETAIL.contract,
        tools: [
          {
            ...DETAIL.contract.tools[0],
            effect_kind: "read",
            effect_evidence: evidence,
          },
        ],
        tool_certification: [certification],
        base_environment: { orders: [{ id: "order-1" }] },
        refusal_signature: "Order not found",
        actors: [actor],
      },
      world: {
        ...DETAIL.world,
        runtime: { services: ["agent"], readiness: { path: "/health" } },
      },
      scenarios: [
        {
          ...DETAIL.scenarios[0],
          sub_goals: [
            {
              name: "identity_checked",
              what: "Identity was checked",
              kind: "judge",
              output: "pass_fail",
              overlay: "authentication",
            },
          ],
        },
      ],
    };

    const { env, envState } = harnessDetailToEnvironment(detail);

    expect(env.tools[0]).toMatchObject({
      effectKind: "read",
      effectEvidence: evidence,
      certification,
    });
    expect(env.baseEnvironment).toEqual({ orders: [{ id: "order-1" }] });
    expect(env.refusalSignature).toBe("Order not found");
    expect(env.actors).toEqual([actor]);
    expect(env.runtime).toEqual({ readiness: { path: "/health" } });
    expect(envState.scenarios[0].subTasks[0]).toMatchObject({
      output: "pass_fail",
      overlay: "authentication",
    });
  });

  it("leaves the new fields empty when the contract does not carry them", () => {
    const { env } = harnessDetailToEnvironment(DETAIL);

    expect(env.tools[0]).toMatchObject({
      effectKind: null,
      effectEvidence: null,
      certification: null,
    });
    expect(env.baseEnvironment).toBeNull();
    expect(env.refusalSignature).toBeNull();
    expect(env.actors).toBeNull();
    expect(env.runtime).toBeNull();
  });

  it("treats the empty world facts a provider build sends as absent", () => {
    const { env } = harnessDetailToEnvironment({
      ...DETAIL,
      contract: {
        ...DETAIL.contract,
        base_environment: {},
        refusal_signature: "",
      },
    });

    expect(env.baseEnvironment).toBeNull();
    expect(env.refusalSignature).toBeNull();
  });

  it("maps source-reading and source-failed stages without flagging awaitingApproval or needs_input buildStatus", () => {
    const reading = harnessDetailToEnvironment({
      ...DETAIL,
      overview: {
        ...DETAIL.overview,
        status: "reading",
        stage: "reading_sources",
      },
    }).env;
    expect(reading.status).toBe(ENV_STATUS.READING_SOURCES);
    expect(reading.buildStatus).toBe(BUILD_STATUS.BUILDING);
    expect(reading.awaitingApproval).toBe(false);

    const applying = harnessDetailToEnvironment({
      ...DETAIL,
      overview: {
        ...DETAIL.overview,
        status: "applying_sources",
        stage: "applying_sources",
      },
    }).env;
    expect(applying.status).toBe(ENV_STATUS.APPLYING_SOURCES);
    expect(applying.buildStatus).toBe(BUILD_STATUS.BUILDING);
    expect(applying.awaitingApproval).toBe(false);

    const failed = harnessDetailToEnvironment({
      ...DETAIL,
      overview: {
        ...DETAIL.overview,
        status: "needs_input",
        stage: "source_read_failed",
      },
    }).env;
    expect(failed.status).toBe(ENV_STATUS.SOURCE_FAILED);
    expect(failed.buildStatus).toBe(BUILD_STATUS.BUILDING);
    expect(failed.awaitingApproval).toBe(false);

    const needsRepair = harnessDetailToEnvironment({
      ...DETAIL,
      overview: {
        ...DETAIL.overview,
        status: "needs_input",
        stage: "source_needs_repair",
      },
    }).env;
    expect(needsRepair.status).toBe(ENV_STATUS.NEEDS_REVIEW);
    expect(needsRepair.buildStatus).toBe(BUILD_STATUS.BUILDING);
    expect(needsRepair.awaitingApproval).toBe(false);
  });
});
