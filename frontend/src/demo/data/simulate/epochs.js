/* Epochs: the list, one epoch, starting and stopping one, and its patch. */
import { on, reply } from "../../router";
import {
  ENVIRONMENTS,
  envById,
  envOfRun,
  newestFirst,
  runById,
  versionOf,
} from "../world/environments";
import {
  EPOCHS,
  advanceEpoch,
  casesOf,
  checkRunOf,
  epochById,
  startEpoch,
} from "../world/epochs";
import { callsOf, scenarioRowsOf } from "../world/results";
import { sandboxLog } from "./sandboxLog";
import { defaultsOf, has, paged } from "./shared";

const LIVE = ["queued", "running", "stopping"];
const SURFACES = [
  ["prompt", "Prompt"],
  ["tools", "Tools"],
  ["settings", "Settings"],
  ["code", "Code"],
];
const STAGES = {
  reproduce: "Reproduce the failures",
  diagnose: "Diagnose",
  search: "Propose changes",
  verify: "Check on unseen scenarios",
};

const agentRef = (env, version) => ({
  id: env.agent.id,
  name: env.agent.name,
  kind: "source",
  version_id: version.id,
  version_number: version.n,
  ref: version.ref ?? null,
});

const checkRuns = (epoch, state) => [
  {
    run_id: null,
    test_execution_id: checkRunOf(epoch)?.id ?? null,
    label: "baseline",
    state,
    cost_credits: Math.min(12, epoch.spent),
  },
];

const nameOf = (env, key) =>
  env.scenarios.find((one) => one.key === key)?.name ?? key;

const verdictOf = (env, one) => {
  if (one.outcome === "pending") return null;
  const failed = one.checks.find((check) => check.status === "failed");
  return {
    accepted: one.outcome === "winner",
    reason: failed?.detail ?? "Every check passed.",
    target_pass_rate: one.target.map((v) => v / 100),
    held_back_pass_rate: one.heldBack.map((v) => v / 100),
    must_pass_regressions: one.regressions ?? [],
    must_pass_within_noise: [],
    tiers: one.checks,
  };
};

const candidateRow = (env, epoch, one, detailed) => ({
  id: one.id,
  attempt: one.n,
  display_number: one.n,
  agent_version_id: one.versionId,
  version_number: one.version ?? epoch.base + 1,
  summary: one.summary,
  outcome: one.outcome,
  verdict: verdictOf(env, one),
  check_runs: one.target
    ? [
        {
          run_id: null,
          test_execution_id: checkRunOf(epoch, one)?.id ?? null,
          label: "candidate",
          state: "completed",
          cost_credits: one.spent,
        },
      ]
    : [],
  cost_credits: one.spent,
  pull_request_url: "",
  created_at: epoch.startedAt,
  ...(detailed && {
    wording: {
      headline:
        one.outcome === "winner"
          ? "Better on scenarios it never saw"
          : one.outcome === "pending"
            ? "Being checked"
            : "Not better",
      must_pass: one.regressions?.length
        ? `${one.regressions.map((key) => nameOf(env, key)).join(", ")} broke`
        : "No must-pass scenario broke",
      must_pass_broken: one.regressions?.length ?? 0,
      changes: one.summary,
      caveats: [],
    },
  }),
});

const epochRow = (epoch, detailed = false) => {
  const env = envById(epoch.envId);
  const run = runById(epoch.runId);
  const base = versionOf(env, "agent", epoch.base);
  const current = versionOf(env, "agent", defaultsOf(env).agent);
  const { target, held, mustPass } = casesOf(epoch);
  const winner = epoch.candidates.find((one) => one.outcome === "winner");
  const live = LIVE.includes(epoch.state);
  return {
    id: epoch.id,
    number: epoch.n,
    mode: "epoch",
    baseline_run: null,
    checked_version: null,
    environment_id: env.id,
    environment: {
      name: env.name,
      version: run.env,
      default_agent_version_id: current.id,
    },
    source_run_id: run.id,
    source_run_number: run.n,
    base_agent_version_id: base.id,
    agent: agentRef(env, base),
    state: epoch.state,
    stage: STAGES[epoch.step] ?? "",
    step: live ? (epoch.step === "diagnose" ? "search" : epoch.step) : "done",
    plan: {
      target: target.length,
      held_back: held.length,
      must_pass: mustPass.length,
      protected: mustPass.length,
      max_candidates: 4,
      repeats: 3,
      baseline_spread_pts: 4,
    },
    diagnosis: epoch.causes?.length ? { causes: epoch.causes } : null,
    request: {
      target_scenario_keys: epoch.targets ?? target,
      protected_scenario_keys: mustPass,
      held_back_scenario_keys: held,
      failing_sub_goals: ["refund_correct"],
      surfaces: ["prompt", "tools"],
      locked_paths: [],
      budget_credits: epoch.budget,
      max_minutes: epoch.minutes,
      allowed_models: [],
      proposer_model: null,
      reply_latency_margin_pct: 20,
      cost_margin_pct: 20,
      observes_models: true,
      meters_agent_cost: true,
      measured_automatically: true,
    },
    spent_credits: epoch.spent,
    committed_credits: live ? 20 : 0,
    report: live
      ? null
      : {
          ending: epoch.state,
          summary: epoch.summary,
          winner_candidate_id: winner?.id ?? null,
          flaky_protected: [],
          stopped_at_budget: null,
        },
    failure: null,
    retried_from_id: null,
    retryable: !live && epoch.state !== "ready",
    continuable: false,
    lineage_spent_credits: epoch.spent,
    lineage_budget_credits: epoch.budget,
    estimated_seconds_remaining: live ? 900 : null,
    queue: null,
    notify_me: false,
    agent_moved_on: false,
    current_agent_version: {
      id: current.id,
      version_number: current.n,
      label: current.label,
      ref: current.ref ?? null,
    },
    closed_as: null,
    closed_at: null,
    closed_by: null,
    attempt_of_id: null,
    counted: null,
    limited_validation: false,
    held_back_verified_min: 3,
    issue: null,
    from_issue: false,
    check_runs: checkRuns(epoch, "completed"),
    variations_progress: null,
    candidates: epoch.candidates.map((one) =>
      candidateRow(env, epoch, one, detailed),
    ),
    started_at: epoch.startedAt,
    finished_at: epoch.finishedAt,
    created_at: epoch.startedAt,
    ...(detailed && {
      eval_warnings: [],
      eval_grading: live ? "none" : "done",
      flaky_protected_text: [],
      scenario_names: Object.fromEntries(
        env.scenarios.map((one) => [one.key, one.name]),
      ),
      recheck_preview: null,
    }),
  };
};

const all = () => {
  EPOCHS.forEach(advanceEpoch);
  return [...EPOCHS].reverse();
};

const list = ({ query }) => {
  const states = [query.state ?? query.states ?? []]
    .flat()
    .flatMap((one) => String(one).split(","))
    .filter(Boolean);
  const inScope = all().filter(
    (one) =>
      (!query.agent_definition_id ||
        envById(one.envId).agent.id === query.agent_definition_id) &&
      (!states.length || states.includes(one.state)) &&
      (has(`epoch ${one.n}`, query.search) ||
        has(envById(one.envId).name, query.search)),
  );
  const shown = inScope.filter(
    (one) => !query.environment_id || one.envId === query.environment_id,
  );
  const envs = ENVIRONMENTS.filter((env) => env.type === "chat");
  return paged(
    shown.map((one) => epochRow(one)),
    query,
    {
      environment_counts: Object.fromEntries(
        envs.map((env) => [
          env.id,
          inScope.filter((one) => one.envId === env.id).length,
        ]),
      ),
      environments: envs.map((env) => ({
        id: env.id,
        name: env.name,
        agent_type: env.type,
      })),
    },
  );
};

export const withEpoch = (handler) => (request) => {
  const epoch = epochById(request.params.id);
  if (!epoch) return reply(404, { detail: "This epoch was not found." });
  advanceEpoch(epoch);
  return handler(epoch, request);
};

const patchOf = (one) =>
  one.diff
    .map(([path, added, removed]) =>
      [
        `diff --git a/${path} b/${path}`,
        `--- a/${path}`,
        `+++ b/${path}`,
        `@@ -4,${removed ? 3 : 2} +4,${2 + added.split("\n").length} @@`,
        ` ${path.endsWith(".py") ? "def start_refund(item, amount):" : "Find the order first."}`,
        ...(removed ? [`-${removed}`] : []),
        `+${added}`,
        ` ${path.endsWith(".py") ? "    return refunds.create(item, amount)" : "Keep replies short."}`,
      ].join("\n"),
    )
    .join("\n");

const epochLogs = (epoch) => {
  const at = Object.keys(STAGES).indexOf(epoch.step ?? "verify");
  const live = LIVE.includes(epoch.state);
  return sandboxLog({
    id: `sample-epoch-${epoch.n}`,
    scope: "epoch",
    title: `Epoch ${epoch.n}`,
    startedAt: epoch.startedAt,
    finishedAt: epoch.finishedAt,
    outcome: { stopped: "stopped" }[epoch.state],
    steps: Object.entries(STAGES)
      .slice(0, epoch.state === "stopped" ? 2 : at + 1)
      .map(([id, name], i) => ({
        id,
        name,
        running: live && i === at,
        lines: [
          name,
          ...(id === "search" ? epoch.candidates.map((c) => c.summary) : []),
        ],
      })),
  });
};

const launchOptions = ({ query }) => {
  const env =
    envById(query.environment_id) ?? envOfRun(query.source_run_id ?? "");
  const run =
    runById(query.source_run_id) ??
    newestFirst(env?.runs ?? []).find((one) => one.state === "completed");
  if (!env || !run) return reply(404, { detail: "This run was not found." });
  const version = versionOf(env, "agent", run.agent);
  const rows = scenarioRowsOf(callsOf(env, run));
  const failed = rows.filter((row) => row.result !== "passed");
  return {
    source_run: {
      id: run.id,
      number: run.n,
      state: run.state,
      finished_at: run.completedAt,
    },
    environment: { id: env.id, name: env.name, version: run.env },
    agent: agentRef(env, version),
    scenarios: rows.map((row) => ({
      key: row.key,
      name: nameOf(env, row.key),
      passed: row.result === "passed",
      failing_sub_goals:
        row.result === "passed"
          ? []
          : row.trials[0].sub_goal_results
              .filter((goal) => goal.passed === false)
              .map((goal) => goal.display_name),
      evidence_import_id: null,
      split: null,
    })),
    suggested: {
      target_scenario_keys: failed.map((row) => row.key),
      protected_scenario_keys: env.scenarios
        .filter((one) => one.mustPass)
        .map((one) => one.key),
    },
    surfaces: SURFACES.map(([id, label]) => ({
      id,
      label,
      allowed: true,
      reason: null,
    })),
    defaults: {
      surfaces: ["prompt", "tools"],
      locked_paths: [],
      budget_credits: 200,
      max_minutes: 60,
      allowed_models: [],
      agent_cost_metered: true,
      agent_calls_unmeasured: false,
      reply_latency_margin_pct: 20,
      cost_margin_pct: 20,
    },
    limits: {
      budget_credits_max: 1000,
      max_minutes_max: 240,
      scenarios_min: 1,
      cases_min: 3,
      variations_per_case: 3,
      variations_per_case_max: 5,
      verified_cases_min: 3,
      scenarios_max: 50,
    },
    engine_models: [],
    blocked: null,
    variations_blocked: null,
    held_back_scenario_keys: null,
    ship: { path: "make_default", blocked: null },
    held_back_from: "sample",
    locked_version_label: null,
    quotas: null,
    must_pass_summary: null,
    excluded_without_sub_goal_count: 0,
  };
};

const verifyOptions = ({ query }) => {
  const env = envById(query.environment_id) ?? ENVIRONMENTS[0];
  const done = newestFirst(env.runs).filter((one) => one.state === "completed");
  return {
    environment: {
      id: env.id,
      name: env.name,
      version: defaultsOf(env).environment,
    },
    agent_versions: [...env.agentVersions].reverse().map((one) => ({
      id: one.id,
      version_number: one.n,
      label: one.label,
      ref: one.ref ?? null,
      is_default: defaultsOf(env).agent === one.n,
      created_at: one.at,
    })),
    baseline_runs: done.map((run) => {
      const rows = scenarioRowsOf(callsOf(env, run));
      return {
        id: run.id,
        number: run.n,
        agent_version_id: versionOf(env, "agent", run.agent).id,
        agent_version_label: `v${run.agent}`,
        finished_at: run.completedAt,
        scenario_count: rows.length,
        failed_count: rows.filter((row) => row.result === "failed").length,
      };
    }),
    selected_run_id: done[0]?.id ?? null,
    counts: { total: 40, held_back: 3, must_pass: 5 },
    attempts: { used: 0, max: 10 },
    blocked: null,
  };
};

const start = ({ body }) => {
  const env = envOfRun(body.source_run_id) ?? envById(body.environment_id);
  const run =
    runById(body.source_run_id) ??
    newestFirst(env.runs).find((one) => one.state === "completed");
  const epoch = startEpoch({
    runId: run.id,
    base: run.agent,
    budget: body.budget_credits,
    minutes: body.max_minutes,
    targets: body.target_scenario_keys,
  });
  return reply(201, epochRow(epoch, true));
};

const stop = withEpoch((epoch) => {
  epoch.state = "stopped";
  epoch.finishedAt = new Date().toISOString();
  epoch.summary = "Stopped before a change was accepted.";
  epoch.candidates.forEach((one) => {
    if (one.outcome === "pending") {
      Object.assign(one, {
        outcome: "rejected",
        target: [0, 0],
        heldBack: [0, 0],
        checks: [
          { name: "static", status: "passed", detail: "" },
          { name: "target", status: "skipped", detail: "Epoch stopped" },
        ],
      });
    }
  });
  return epochRow(epoch, true);
});

const ship = withEpoch((epoch) => {
  const env = envById(epoch.envId);
  const winner = epoch.candidates.find((one) => one.outcome === "winner");
  if (winner?.version)
    env.defaults = { ...env.defaults, agent: winner.version };
  return { outcome: "activated" };
});

const BASE = "/simulate/api/agent-fix-runs";
export const epochRoutes = [
  on(`get ${BASE}/`, list),
  on(`post ${BASE}/`, start),
  on(`get ${BASE}/launch-options/`, launchOptions),
  on(`get ${BASE}/verify-options/`, verifyOptions),
  on(`get ${BASE}/{id}/logs/`, withEpoch(epochLogs)),
  on(
    `get ${BASE}/{id}/`,
    withEpoch((epoch) => epochRow(epoch, true)),
  ),
  on(`post ${BASE}/{id}/stop/`, stop),
  on(`post ${BASE}/{id}/candidates/{candidate_id}/make-default/`, ship),
  on(
    `get ${BASE}/{id}/candidates/{candidate_id}/patch/`,
    withEpoch((epoch, { params }) => {
      const one = epoch.candidates.find((c) => c.id === params.candidate_id);
      return one ? patchOf(one) : reply(404, { detail: "Not found." });
    }),
  ),
];
