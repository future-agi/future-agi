/* The environments list, one environment and its build job. */
import {
  DAY,
  HOUR,
  MINUTE,
  SECOND,
  ago,
  digest,
  newId,
  nowIso,
  uid,
} from "../../ids";
import { on, reply } from "../../router";
import { ENVIRONMENTS, newestFirst, versionOf } from "../world/environments";
import { membersOf } from "../world/members";
import { countOutcomes, callsOf, personaDetails } from "../world/results";
import { defaultsOf, has, paged, runResults, withEnv } from "./shared";
import { advanceBuilds, startBuild } from "../world/builds";
import { connectAgent, connectedAgent } from "../world/connectedAgents";
import { answerParkedQuestion, hotelConversation } from "./parkedQuestion";
import { runStats } from "./runRow";

const REACHED = ["needs_input", "building"];
const isBuilt = (env) => !REACHED.includes(env.status);

const numbered = (version) =>
  version
    ? {
        id: version.id,
        version_number: version.n,
        ref: version.ref ?? null,
        commit_sha: version.commit ?? null,
      }
    : null;

export const lastRunRow = (env, run) => {
  const outcomes = countOutcomes(callsOf(env, run));
  return {
    ...runStats(env, run),
    kind: "environment",
    test_execution_id: run.id,
    run_test_id: env.runTestId,
    run_test_name: env.name,
    run_number: run.n,
    status: run.state,
    environment: { id: env.id, name: env.name },
    agent_version: numbered(versionOf(env, "agent", run.agent)),
    environment_version: numbered(versionOf(env, "environment", run.env)),
    partial: false,
    outcome_passed: outcomes.passed,
    outcome_failed: outcomes.failed,
    outcome_errored: 0,
    outcome_skipped: 0,
    outcome_cancelled: outcomes.cancelled,
    outcome_no_score: 0,
    outcome_status:
      run.state === "running"
        ? "running"
        : outcomes.failed
          ? "failed"
          : "passed",
    pass_rate:
      outcomes.passed + outcomes.failed
        ? Math.round(
            (outcomes.passed / (outcomes.passed + outcomes.failed)) * 100,
          )
        : null,
    scored: outcomes.passed + outcomes.failed,
    started_at: run.startedAt,
    completed_at: run.completedAt,
  };
};

const lastRunOf = (env) => {
  const run = newestFirst(env.runs).find((one) => one.state === "completed");
  return run ? lastRunRow(env, run) : null;
};

const baseOf = (env) => {
  const current = defaultsOf(env);
  return {
    id: env.id,
    name: env.name,
    description: env.description,
    domain: env.domain,
    source_kind: env.sourceKind,
    agent_type: env.type,
    status: env.status,
    stage: env.stage,
    scenario_count: membersOf(env, current.suite).length,
    sub_goals_count: isBuilt(env) ? env.tools.length : null,
    tools_count: isBuilt(env) ? env.tools.length : null,
    runs_count: env.runs.length,
    agent_version: numbered(versionOf(env, "agent", current.agent)),
    environment_version: numbered(
      versionOf(env, "environment", current.environment),
    ),
    agent_policy: "follow",
    last_updated: env.updatedAt,
    created_at: env.createdAt,
  };
};

const listItem = (env) => ({
  ...baseOf(env),
  agent: { id: env.agent.id, name: env.agent.name },
  ...(env.runs.length && { last_run: lastRunOf(env) }),
  epoch_pickable: isBuilt(env) && env.type === "chat",
});

const STATUSES = [
  "reading",
  "reading_sources",
  "applying_sources",
  "source_failed",
  "needs_review",
  "awaiting_approval",
  "needs_input",
  "building",
  "running",
  "completed",
  "failed",
];

const list = ({ query }) => {
  advanceBuilds();
  const wanted = String(query.status || "")
    .split(",")
    .filter(Boolean);
  const found = ENVIRONMENTS.filter(
    (env) =>
      (has(env.name, query.search) || has(env.description, query.search)) &&
      (!query.agent_type || env.type === query.agent_type) &&
      (!query.agent_definition_id ||
        env.agent.id === query.agent_definition_id),
  );
  const shown = wanted.length
    ? found.filter((env) => wanted.includes(env.status))
    : found;
  return paged(shown.map(listItem), query, {
    status_counts: Object.fromEntries(
      STATUSES.map((status) => [
        status,
        found.filter((env) => env.status === status).length,
      ]),
    ),
    listed_total: ENVIRONMENTS.length,
  });
};

const columnsOf = (names) =>
  names.map((name, i) => ({
    name,
    type: /price|amount|count/.test(name) ? "number" : "string",
    pk: i === 0,
    nullable: i > 1,
  }));

const toolStatus = (tool) => ({
  tool: tool.name,
  status: "simulated",
  status_label: "Simulated",
  status_reason: null,
  reset_between_trials: true,
  runs_at: null,
  writes: tool.writes,
  description: tool.description,
  arguments: Object.entries(tool.args).map(([name, type], i) => ({
    name,
    type,
    unit: null,
    values: null,
    required: i === 0,
    min: null,
    max: null,
  })),
  returns: [{ name: "result", kind: "object" }],
  requires: [],
  refuses: "",
  effect: tool.writes ? "write" : "read",
  effects: tool.writes ? tool.description : "",
  tables: {
    recorded: true,
    read: tool.writes ? [] : tool.tables,
    changed: tool.writes ? tool.tables : [],
    label: tool.tables.join(", ") || "No tables",
  },
});

const contractOf = (env) => ({
  agent: env.agent.name,
  one_liner: env.description,
  modality: env.type === "voice" ? "voice" : "text",
  call_direction: env.type === "voice" ? "inbound" : null,
  domain: { label: env.domain },
  system_prompt: env.prompt,
  system_prompt_origin: {
    kind: "file",
    path: "agent/prompt.md",
    field: "",
    line: 1,
    sha256: null,
  },
  system_prompt_excerpt: env.prompt,
  tools: env.tools.map((tool) => ({
    name: tool.name,
    description: tool.description,
    args: Object.keys(tool.args),
    arg_types: tool.args,
    effect: tool.writes ? "write" : "read",
  })),
  real_use_cases: [...new Set(env.scenarios.map((one) => one.useCase))],
  real_use_case_details: [
    ...new Set(env.scenarios.map((one) => one.useCase)),
  ].map((text) => ({
    text,
    short: text,
    origin: null,
    enforced_by: [],
    sub_goal: "",
  })),
  hard_constraints: env.rules,
  hard_constraint_details: env.rules.map((text) => ({
    text,
    short: null,
    origin: {
      kind: "file",
      path: "agent/prompt.md",
      field: "",
      line: 6,
      sha256: null,
    },
    enforced_by: [],
    sub_goal: "",
  })),
  untestable_rules: [],
  data_schema_columns: Object.fromEntries(
    env.tables.map(([name, , fields]) => [name, columnsOf(fields)]),
  ),
  data_schema_tables: env.tables.map(([name, , fields]) => ({
    name,
    columns: columnsOf(fields),
    primary_key: [fields[0]],
    foreign_keys: [],
  })),
  tool_certification: env.tools.map((tool) => ({
    tool: tool.name,
    availability: "certified",
    probe_mode: tool.writes ? "disposable_world" : "read_only",
    reason: "",
  })),
  workers: [],
  open_questions: [],
  amendments: [],
  amendment_details: [],
  actors: [],
  sub_goals: env.tools.map((tool) => {
    const goal = env.scenarios
      .flatMap((one) => one.tools.map((name, i) => [name, one.subGoals[i]]))
      .find(([name]) => name === tool.name)?.[1];
    return {
      name: goal?.name ?? tool.name,
      what: goal?.what ?? tool.description,
      kind: "checkpoint",
      claim: goal?.what ?? tool.description,
      check: "",
      output: "",
      overlay: "",
    };
  }),
  call_actors: [],
  door_reach: {},
  production_only: [],
  tool_status: env.tools.map(toolStatus),
  from_draft: false,
  fault_targets: [],
  end_conditions: {
    max_turns: 30,
    max_duration_seconds: 600,
    clock: env.type === "voice" ? "real-time" : "stepped",
    ended_reasons: ["customer_ended", "max_turns"],
    terminate_reasons: ["customer_ended"],
    truncate_reasons: ["max_turns"],
  },
  notes: null,
  chosen_evals: env.evals.map((one) => one.name),
  provenance: {
    source: { repository: env.repository ?? null },
    built_by: "alk",
    attempt: 1,
    snapshot: null,
    digests: {},
    authored_at: {},
  },
});

const worldOf = (env) => {
  const total = env.tables.reduce((sum, [, rows]) => sum + rows, 0);
  return {
    runtime: { python: "3.12" },
    personas: [...new Set(env.scenarios.map((one) => one.persona.name))].map(
      (name) => ({
        name,
        scenario_keys: env.scenarios
          .filter((one) => one.persona.name === name)
          .map((one) => one.key),
      }),
    ),
    stores: [
      {
        capability: "database",
        engine: "postgres",
        strategy: "copy",
        tables: env.tables.map(([name, rows, fields]) => ({
          name,
          rows,
          internal: false,
          columns: columnsOf(fields),
        })),
        total_rows: total,
      },
    ],
    tables: env.tables.map(([name, rows, fields]) => ({
      name,
      rows,
      note: null,
      fields: columnsOf(fields).map(({ name: field, type }) => ({
        name: field,
        type,
      })),
    })),
    total_rows: total,
    surface: null,
  };
};

export const personaOf = (persona, opening = "") => ({
  name: persona.name,
  gender: persona.gender,
  age_group: persona.age,
  occupation: persona.occupation,
  location: persona.location,
  personality: persona.personality,
  communication_style: persona.style,
  initial_message: opening,
  languages: ["English"],
  accent: persona.accent,
  multilingual: false,
  keywords: [],
});

const lastOutcomes = (env) => {
  const run = newestFirst(env.runs).find((one) => one.state === "completed");
  return new Map(
    run ? runResults(env, run).rows.map((row) => [row.key, row]) : [],
  );
};

const detailScenario = (scenario, last) => ({
  scenario_key: scenario.key,
  scenario_id: scenario.id,
  name: scenario.name,
  instruction: scenario.situation,
  use_case: scenario.useCase,
  branch: null,
  tests: scenario.outcome,
  fixture: null,
  steps: null,
  sub_goals: scenario.subGoals.map((goal) => ({
    ...goal,
    kind: "checkpoint",
    claim: goal.what,
    output: "",
    overlay: "",
  })),
  actors: [],
  door_problem: null,
  persona: personaOf(scenario.persona, scenario.opening),
  situation: scenario.situation,
  outcome: scenario.outcome,
  status: last?.result ?? "ready",
  call_execution_id: last?.trials[0].id ?? null,
});

export const evalItem = (env, one) => ({
  name: one.name,
  description: one.description,
  source: "system",
  tags: ["Simulation"],
  required_keys: ["conversation"],
  agent_type: env.type,
  modality: env.type === "voice" ? "voice" : "text",
  credits_per_run: 1,
  charges_judge_tokens: true,
  inputs: [{ key: "conversation", source: "transcript", label: "Transcript" }],
  required: one.required,
  pass_threshold: 0.5,
});

const detail = (env) => {
  const built = isBuilt(env);
  const base = baseOf(env);
  const last = lastOutcomes(env);
  const run = newestFirst(env.runs)[0];
  return {
    id: env.id,
    overview: {
      ...base,
      flows_count: built ? 5 : null,
      guardrails_count: built ? env.rules.length : null,
      personas_count: built
        ? new Set(env.scenarios.map((one) => one.persona.name)).size
        : null,
      evaluations_count: env.evals.length,
      run: {
        run_test_id: env.runs.length || built ? env.runTestId : null,
        test_execution_id: run?.id ?? null,
        simulation_url: null,
      },
      agent: {
        id: env.agent.id,
        name: env.agent.name,
        provider: env.agent.provider,
        versions_count: env.agentVersions.length,
        active_version: `v${defaultsOf(env).agent}`,
      },
      ...(env.image && {
        container_image: {
          image_ref: env.image,
          resolved_image_digest: `sha256:${digest(env.image)}`,
          runtime: "docker",
          inspected_at: env.createdAt,
        },
      }),
      connect: null,
    },
    contract: built ? contractOf(env) : null,
    world: built ? worldOf(env) : null,
    scenarios: membersOf(env, defaultsOf(env).suite).map((one) =>
      detailScenario(one, last.get(one.key)),
    ),
    evaluations: {
      selected: env.evals.map((one) => ({
        ...evalItem(env, one),
        id: one.id,
        runnable: true,
        editable: true,
      })),
      suggested: [],
      results: [],
    },
    settings: {
      schema_version: "1",
      source: {
        kind: env.sourceKind,
        repository: env.repository ?? null,
        ref: "main",
      },
      agent: {
        connector: env.type === "voice" ? "vapi" : "http",
        mode: "source",
        call_direction: env.type === "voice" ? "inbound" : null,
        config: {},
        secret_refs: [],
        secrets: [],
        credential_files: [],
      },
      runtime: {},
      security: {},
      artifacts: {},
      scenario_count: env.scenarios.length,
      seed: "42",
      enable_tool_evaluation: true,
      allow_production_scenarios: true,
      workspace_id: uid("workspace"),
    },
    composition: null,
    actors_tab: null,
  };
};

const STEPS = [
  ["understanding_agent", "Reading the agent"],
  ["generating_environment", "Designing the environment"],
  ["generating_data", "Writing sample records"],
  ["generating_scenarios", "Writing scenarios"],
  ["validating_scenarios", "Checking scenarios"],
  ["completed", "Ready"],
];

const eventsOf = (env) => {
  // A parked question comes after the second step.
  const reached = 1 + STEPS.findIndex(([stage]) => stage === env.stage) || 2;
  const started = Date.parse(env.createdAt);
  return STEPS.slice(0, reached).map(([stage], i) => ({
    event_id: uid(`${env.key}:event:${stage}`),
    sequence: i + 1,
    stage,
    type: "stage_changed",
    payload: { stage },
    emitted_at: new Date(
      started + i * (env.timed ? 5 * SECOND : 6 * MINUTE),
    ).toISOString(),
  }));
};

export const jobOf = (env) => {
  const run = newestFirst(env.runs)[0];
  return {
    job: {
      job_id: env.id,
      run_id: uid(`${env.key}:build`),
      source: { kind: env.sourceKind, repository: env.repository ?? null },
      metadata: { name: env.name, environment_name: env.name },
      runtime: {},
      run_test_id: env.runs.length ? env.runTestId : null,
      test_execution_id: run?.id ?? null,
    },
    status: {
      state: env.stage === "completed" ? "completed" : "running",
      stage: env.stage,
      updated_at: env.updatedAt,
      attempt: 1,
      attempt_started_at: env.createdAt,
      completed_scenarios: env.scenarios.length,
      failed_scenarios: 0,
      active_scenarios: 0,
      queued_scenarios: 0,
      total_scenarios: isBuilt(env) ? env.scenarios.length : 20,
      deadline_at: ago(-DAY),
      cancel_requested_at: null,
      failure: null,
    },
    events: eventsOf(env),
    stage_outputs: [],
    scenarios: env.scenarios.map((one) => ({
      scenario_key: one.key,
      scenario_id: one.id,
      name: one.name,
      instruction: one.situation,
      use_case: one.useCase,
      call_execution_id: null,
      status: "ready",
    })),
    receipts: [],
    platform: {
      run_test_id: env.runs.length ? env.runTestId : null,
      test_execution_id: run?.id ?? null,
      url: null,
    },
    versioning: {
      enabled: isBuilt(env),
      nudges_enabled: false,
      backfill: { state: "completed", error: null, updated_at: env.createdAt },
    },
    conversation:
      env.key === "hotel" ? hotelConversation(env) : quietConversation(env),
  };
};

const READY_TEXT = (env) =>
  `${env.name} is ready. It has ${env.scenarios.length} scenarios and ${env.tools.length} tools. What should I change?`;
const chats = new Map();
export const messagesOf = (env) => {
  if (!chats.has(env.id)) {
    chats.set(env.id, [
      message(
        env,
        1,
        "assistant",
        isBuilt(env)
          ? READY_TEXT(env)
          : env.timed
            ? "I've started the build. You can leave this page; I'll carry on."
            : "I'm writing the scenarios now. You can leave this page; I'll carry on.",
        env.createdAt,
      ),
    ]);
  }
  return chats.get(env.id);
};

export function message(env, sequence, role, content, at = nowIso()) {
  return {
    message_id: uid(`${env.key}:message:${sequence}`),
    sequence,
    role,
    kind: "message",
    state: "completed",
    stage: env.stage,
    content,
    payload: {},
    created_at: at,
  };
}

// Written once the chat is first opened, so a finished build says so later.
const announceReady = (env, messages) => {
  if (!env.timed || !isBuilt(env) || env.announced) return;
  env.announced = true;
  messages.push(
    message(env, messages.length + 1, "assistant", READY_TEXT(env)),
  );
};

function quietConversation(env) {
  const messages = messagesOf(env);
  announceReady(env, messages);
  return {
    conversation_id: uid(`${env.key}:conversation`),
    job_id: env.id,
    state: env.stage === "completed" ? "idle" : "running",
    stage: env.stage,
    active_invocation_id: null,
    blocking_input: null,
    messages,
    events: [],
    event_watermark: 0,
    history: { messages: { oldest_sequence: 1, has_older: false } },
    events_has_newer: false,
    runtime: {
      state: "ready",
      warm_until: ago(-HOUR),
      degraded: false,
      available: true,
    },
  };
}

const say = withEnv((env, { body }) => {
  const text = body.content ?? body.message ?? body.text ?? "";
  if (env.key === "hotel") {
    answerParkedQuestion(env, text);
    return jobOf(env);
  }
  const messages = messagesOf(env);
  messages.push(message(env, messages.length + 1, "user", text));
  messages.push(
    message(
      env,
      messages.length + 1,
      "assistant",
      "Noted. This sample environment has no builder behind it, so nothing changes here.",
    ),
  );
  return jobOf(env);
});

const suites = (env) => ({ suites: (env.namedSuites ??= []) });
const addSuite = (env, { body }) => {
  const one = {
    id: newId("suite"),
    name: body.name,
    description: body.description ?? "",
    version: 1,
    scenario_keys: body.scenario_keys ?? [],
    revs: {},
    updated_at: nowIso(),
  };
  suites(env).suites.push(one);
  return reply(201, one);
};

const buildLogs = (env) => {
  const started = Date.parse(env.createdAt);
  const steps = eventsOf(env).map((event, i, all) => {
    const now = i === all.length - 1 && env.stage !== "completed";
    const [, name] = STEPS[i];
    return {
      id: event.stage,
      name,
      summary: now ? "In progress" : "Done",
      status: now ? "running" : "done",
      start_ms: Date.parse(event.emitted_at) - started,
      duration_ms: now ? null : 6 * MINUTE,
      duration_share_pct: Math.round(100 / all.length),
      error_count: 0,
      warning_count: 0,
      entries: [
        {
          id: event.event_id,
          ts: event.emitted_at,
          ts_ms: Date.parse(event.emitted_at) - started,
          level: "info",
          source: "system",
          message: name,
          world: null,
          trial_key: null,
          turn_index: null,
          detail: null,
        },
      ],
    };
  });
  const live = env.stage !== "completed";
  return {
    sandbox_id: `sample-${env.key}`,
    scope: "build",
    title: `Build · ${env.name}`,
    available: true,
    unavailable_reason: null,
    live,
    outcome: live ? "running" : "passed",
    status_line: live ? "Running" : "Finished",
    exit_code: live ? null : 0,
    cpu: 2,
    memory_gb: 4,
    disk_gb: 10,
    kept_days: 30,
    total_duration_ms: live ? null : steps.length * 6 * MINUTE,
    slowest_step_id: steps[0]?.id ?? null,
    error_count: 0,
    warning_count: 0,
    started_at: env.createdAt,
    finished_at: live ? null : env.updatedAt,
    cleaned_at: null,
    host: null,
    span: null,
    trial_spans: {},
    turn_error_markers: {},
    truncated: false,
    total_entries: steps.length,
    returned_entries: steps.length,
    next_cursor: null,
    steps,
  };
};

/* "Build environment" on a connected agent, or on one connected with it. */
const create = ({ body }) => {
  const { source = {}, metadata = {} } = body;
  const agent =
    connectedAgent(body.agent_definition_id) ??
    connectAgent({
      name: metadata.name || "New agent",
      provider: source.repository ? "github" : source.kind,
      repository: source.repository ?? null,
      sourceKind: source.kind,
    });
  return reply(
    202,
    jobOf(
      startBuild({
        name: body.metadata?.name || `${agent.name} tests`,
        repository: agent.repository,
        sourceKind: agent.sourceKind,
        agent,
        agentVersion: agent.version,
      }),
    ),
  );
};

const rename = withEnv((env, { body }) => {
  if (body.name) env.name = body.name;
  return detail(env);
});

const remove = withEnv((env) => {
  ENVIRONMENTS.splice(ENVIRONMENTS.indexOf(env), 1);
  return reply(204, null);
});

export const environmentRoutes = [
  on("get /simulate/api/harness-environments/", list),
  on("get /simulate/api/harness-environments/{id}/", withEnv(detail)),
  on("patch /simulate/api/harness-environments/{id}/", rename),
  on("delete /simulate/api/harness-environments/{id}/", remove),
  on("get /simulate/api/harness-environments/{id}/nudges/", () => []),
  on("get /simulate/api/harness-environments/{id}/capabilities/fix/", () => ({
    fix: null,
  })),
  on(
    "get /simulate/api/harness-environments/{id}/named-suites/",
    withEnv(suites),
  ),
  on(
    "post /simulate/api/harness-environments/{id}/named-suites/",
    withEnv(addSuite),
  ),
  on("get /simulate/api/harness-environments/{id}/logs/", withEnv(buildLogs)),
  on("get /simulate/api/harness-jobs/", () => ENVIRONMENTS.map(jobOf)),
  on("post /simulate/api/harness-jobs/", create),
  on("get /simulate/api/harness-jobs/{id}/", withEnv(jobOf)),
  on("post /simulate/api/harness-jobs/{id}/conversation/messages/", say),
  on(
    "post /simulate/api/harness-environments/{id}/runs/{execution_id}/evaluations/",
    () => ({ id: newId("eval") }),
  ),
];
export { personaDetails };
