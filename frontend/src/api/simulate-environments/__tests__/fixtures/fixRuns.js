// Fix my agent v0 reads (GET /simulate/api/agent-fix-runs/{id}/) in the
// contract's exact shape, standing in for the backend until it lands. Field
// names are the contract's, verbatim; every state and agent kind the fix
// page has to render is here once.

const BASE_VERSION_ID = "agv-8";

// The fix's scenarios: the key a call carries and the name the read stores.
const SCENARIOS = [
  { key: "late-cancel", name: "Late cancellation" },
  { key: "late-cancel-2", name: "Late cancellation, repeat caller" },
  { key: "late-cancel-3", name: "Late cancellation, angry caller" },
  { key: "on-time-cancel", name: "Cancellation with notice" },
  { key: "refund-window", name: "Refund window" },
];

const tiers = (overrides = {}) => [
  { name: "static", status: "passed", detail: "1 file changed, 6 lines" },
  {
    name: "target",
    status: "passed",
    detail: "1 of 1 target scenarios passed",
  },
  {
    name: "held-back",
    status: "passed",
    detail: "2 of 2 held-back scenarios passed",
  },
  {
    name: "must-pass",
    status: "passed",
    detail: "9 of 9 must-pass scenarios held",
  },
  { name: "repeats", status: "passed", detail: "3 repeats agree" },
  ...Object.entries(overrides).map(([name, rest]) => ({ name, ...rest })),
];

// Fixed its targets and passed every check but must-pass, on cases the user
// did not protect: it may ship on the user's reason.
export const mustPassRefused = (fixId, attempt, regressions) =>
  candidate(fixId, attempt, "rejected", {
    verdict: {
      accepted: false,
      reason: "must-pass: 1 must-pass scenario regressed",
      target_pass_rate: [0.0, 1.0],
      held_back_pass_rate: [0.17, 0.83],
      must_pass_regressions: regressions.map((r) => r.split(":")[0]),
      must_pass_within_noise: [],
      tiers: tiers().map((t) =>
        t.name === "must-pass"
          ? {
              ...t,
              status: "failed",
              detail: "8 of 9 must-pass scenarios held",
            }
          : t,
      ),
    },
    override: { allowed: true, regressions, reason: "", by: null, at: null },
  });

const candidate = (fixId, attempt, outcome, extra = {}) => ({
  id: `${fixId}-c${attempt}`,
  attempt,
  agent_version_id: `agv-${8 + attempt}`,
  version_number: 8 + attempt,
  summary:
    attempt % 2
      ? "Escalate refused late cancellations to the front desk."
      : "Say when lookup_order applies before answering.",
  outcome,
  verdict: {
    accepted: outcome === "winner" || outcome === "finalist",
    reason:
      outcome === "rejected"
        ? "target: 0 of 1 target scenarios passed"
        : "proven on targets at the acceptance bar; must-pass held",
    target_pass_rate: outcome === "rejected" ? [0.0, 0.0] : [0.33, 1.0],
    held_back_pass_rate: outcome === "rejected" ? null : [0.17, 0.83],
    must_pass_regressions: [],
    must_pass_within_noise: [],
    tiers:
      outcome === "rejected"
        ? [
            {
              name: "static",
              status: "passed",
              detail: "1 file changed, 6 lines",
            },
            {
              name: "target",
              status: "failed",
              detail: "0 of 1 target scenarios passed",
            },
            {
              name: "must-pass",
              status: "skipped",
              detail: "not run: an earlier tier failed",
            },
          ]
        : tiers(),
  },
  check_runs: [
    {
      run_id: `rt-${fixId}`,
      test_execution_id: `te-${fixId}-c${attempt}`,
      label: `c${attempt}-target`,
      state: outcome === "pending" ? "running" : "completed",
    },
  ],
  pull_request_url: "",
  override: { allowed: false, regressions: [], reason: "", by: null, at: null },
  created_at: `2026-10-29T08:${String(10 + attempt).padStart(2, "0")}:05Z`,
  // The server's words for it, as the pull request says them; never composed here.
  wording: {
    headline:
      outcome === "rejected"
        ? "Target pass rate 0% → 0%."
        : "Held-back pass rate 17% → 83%. No must-pass scenario broke.",
    must_pass:
      outcome === "rejected" ? "" : "None of the 9 must-pass scenarios broke.",
    must_pass_broken: 0,
    changes: "Changes instructions.md: 3 lines added, 1 removed.",
    caveats: [],
  },
  ...extra,
});

/** @typedef {import("src/generated/api-contracts/api.schemas").AgentFixRunDetailApi} AgentFixRunDetailApi */
/** @typedef {import("src/generated/api-contracts/api.schemas").AgentFixCandidateDetailApi} AgentFixCandidateDetailApi */
/**
 * A fix detail read as these fixtures hold it: its candidates are always listed.
 * @typedef {Omit<AgentFixRunDetailApi, "candidates"> & { candidates: AgentFixCandidateDetailApi[] }} FixtureFixRun
 */

/** @returns {FixtureFixRun} */
const fix = (id, order, overrides = {}) => ({
  id,
  number: order,
  environment_id: "env-fixture",
  environment: {
    name: "new env",
    version: 1,
    default_agent_version_id: BASE_VERSION_ID,
  },
  source_run_id: "te-source-run-1",
  source_run_number: 1,
  base_agent_version_id: BASE_VERSION_ID,
  agent: {
    name: "Pickup dispatch agent",
    kind: "archive",
    version_number: 8,
    ref: null,
  },
  state: "ready",
  step: "done",
  stage: "Ship",
  request: {
    target_scenario_keys: ["late-cancel"],
    protected_scenario_keys: ["on-time-cancel"],
    held_back_scenario_keys: ["late-cancel-2", "late-cancel-3"],
    failing_sub_goals: ["escalated"],
    surfaces: ["prompt"],
    locked_paths: [],
    budget_credits: 1500,
    max_minutes: 150,
  },
  spent_credits: 412,
  committed_credits: 520,
  plan: {
    target: 6,
    held_back: 2,
    must_pass: 9,
    protected: 1,
    max_candidates: 4,
    repeats: 3,
    baseline_spread_pts: 17,
  },
  diagnosis: {
    causes: ["The instructions never ask the agent to escalate cancellations"],
  },
  report: null,
  failure: null,
  retried_from_id: null,
  retryable: false,
  continuable: false,
  lineage_spent_credits: 412,
  lineage_budget_credits: 1500,
  estimated_seconds_remaining: null,
  notify_me: false,
  agent_moved_on: false,
  current_agent_version: {
    id: BASE_VERSION_ID,
    version_number: 8,
    label: "v8",
    ref: null,
  },
  closed_as: null,
  closed_at: null,
  closed_by: null,
  attempt_of_id: null,
  recheck_preview: null,
  limited_validation: false,
  eval_warnings: [],
  scenario_names: Object.fromEntries(SCENARIOS.map((s) => [s.key, s.name])),
  check_runs: [
    {
      run_id: `rt-${id}`,
      test_execution_id: `te-${id}-baseline`,
      label: "baseline",
      state: "completed",
    },
  ],
  candidates: /** @type {AgentFixCandidateDetailApi[]} */ ([]),
  started_at: `2026-10-${String(10 + order).padStart(2, "0")}T08:06:01Z`,
  finished_at: `2026-10-${String(10 + order).padStart(2, "0")}T08:40:00Z`,
  created_at: `2026-10-${String(10 + order).padStart(2, "0")}T08:06:00Z`,
  ...overrides,
});

const running = { finished_at: null, report: null };

const finishedCandidates = (id) => [
  candidate(id, 1, "rejected"),
  candidate(id, 2, "finalist"),
  candidate(id, 3, "winner", {
    verdict: {
      ...candidate(id, 3, "winner").verdict,
      // As the engine names them: "<scenario key>: <check>".
      must_pass_regressions: ["on-time-cancel: escalated"],
      must_pass_within_noise: ["refund-window: policy_cited"],
    },
    wording: {
      ...candidate(id, 3, "winner").wording,
      headline:
        "Held-back pass rate 17% → 83%. No must-pass scenario broke (1 moved within normal noise).",
      must_pass:
        "None of the 9 must-pass scenarios broke (1 moved within normal noise).",
      caveats: [
        "Must-pass scenario “Refund window” passed less often, within normal noise, so it was not counted.",
      ],
    },
  }),
];

export const FIX_RUN_FIXTURES = [
  fix("fix-queued", 15, {
    ...running,
    state: "queued",
    step: "reproduce",
    stage: "Starting",
    plan: null,
    diagnosis: null,
    started_at: null,
    spent_credits: 0,
    committed_credits: 0,
    check_runs: [],
  }),
  fix("fix-reproduce", 14, {
    ...running,
    state: "running",
    step: "reproduce",
    stage: "Reproduce",
    diagnosis: null,
  }),
  fix("fix-search", 13, {
    ...running,
    state: "running",
    step: "search",
    stage: "Screen · attempt 2",
    candidates: [
      candidate("fix-search", 1, "rejected"),
      candidate("fix-search", 2, "pending", {
        verdict: {
          accepted: false,
          reason: "",
          target_pass_rate: [0.33, 0.67],
          held_back_pass_rate: null,
          must_pass_regressions: [],
          must_pass_within_noise: [],
          tiers: [
            {
              name: "static",
              status: "passed",
              detail: "1 file changed, 4 lines",
            },
            { name: "target", status: "pending", detail: "" },
          ],
        },
      }),
    ],
  }),
  fix("fix-verify", 12, {
    ...running,
    state: "running",
    step: "verify",
    stage: "Verify · attempt 3",
    candidates: finishedCandidates("fix-verify").map((c) =>
      c.outcome === "winner" ? { ...c, outcome: "pending" } : c,
    ),
  }),
  fix("fix-stopping", 11, {
    ...running,
    state: "stopping",
    step: "search",
    stage: "Propose · attempt 2",
    candidates: [candidate("fix-stopping", 1, "rejected")],
  }),
  fix("fix-ready-archive", 10, {
    report: {
      ending: "ready",
      summary: "Found a fix that holds on scenarios it never saw.",
    },
    candidates: finishedCandidates("fix-ready-archive"),
  }),
  fix("fix-ready-github", 9, {
    agent: {
      name: "Pickup dispatch agent",
      kind: "github",
      version_number: 8,
      ref: "main @ 0487e25",
    },
    request: {
      ...fix("x", 0).request,
      surfaces: ["prompt", "code"],
      locked_paths: ["spec.json"],
    },
    report: { ending: "ready", summary: "Found a fix." },
    candidates: finishedCandidates("fix-ready-github"),
  }),
  fix("fix-ready-no-held", 8, {
    request: { ...fix("x", 0).request, held_back_scenario_keys: [] },
    plan: { ...fix("x", 0).plan, target: 3, held_back: 0 },
    report: { ending: "ready", summary: "Proven on the targets only." },
    candidates: finishedCandidates("fix-ready-no-held").map((c) => ({
      ...c,
      wording: {
        ...c.wording,
        headline: "Target pass rate 33% → 100%. No must-pass scenario broke.",
      },
      verdict: {
        ...c.verdict,
        held_back_pass_rate: null,
        must_pass_regressions: [],
        tiers: c.verdict.tiers.filter((t) => t.name !== "held-back"),
      },
    })),
  }),
  fix("fix-ready-shipped", 7, {
    environment: {
      name: "new env",
      version: 1,
      default_agent_version_id: "agv-11",
    },
    report: { ending: "ready", summary: "Found a fix." },
    candidates: finishedCandidates("fix-ready-shipped"),
  }),
  fix("fix-no-improvement", 6, {
    state: "no_improvement",
    report: {
      ending: "no_improvement",
      summary:
        "No safe improvement: every candidate broke a must-pass scenario.",
    },
    candidates: [
      candidate("fix-no-improvement", 1, "rejected"),
      candidate("fix-no-improvement", 2, "rejected"),
    ],
  }),
  fix("fix-not-reproduced", 5, {
    state: "not_reproduced",
    plan: null,
    report: {
      ending: "not_reproduced",
      summary: "The failure did not happen again on the current version.",
    },
  }),
  fix("fix-out-of-budget", 4, {
    state: "out_of_budget",
    spent_credits: 1500,
    committed_credits: 1500,
    report: {
      ending: "out_of_budget",
      summary: "Stopped at the 1,500 credit limit before a candidate held.",
    },
    candidates: [candidate("fix-out-of-budget", 1, "rejected")],
  }),
  fix("fix-stopped", 3, {
    state: "stopped",
    report: null,
    candidates: [candidate("fix-stopped", 1, "rejected")],
  }),
  fix("fix-failed", 2, {
    state: "failed",
    plan: null,
    report: { ending: "failed", summary: "" },
    failure: {
      code: "engine_error",
      message: "The engine could not start the agent's sandbox.",
    },
    retryable: true,
  }),
  fix("fix-unknown-identity", 1, {
    ...running,
    number: null,
    source_run_number: null,
    environment: {
      name: "new env",
      version: null,
      default_agent_version_id: BASE_VERSION_ID,
    },
    state: "running",
    step: "search",
    stage: "Diagnose",
    plan: null,
    diagnosis: null,
  }),
];

const clone = (value) => JSON.parse(JSON.stringify(value));

let store = clone(FIX_RUN_FIXTURES);

export function resetFixRunFixtures() {
  store = clone(FIX_RUN_FIXTURES);
}

// One environment's fixes, as if they were all its own; without one, the
// workspace's, each in its fixture environment.
export function fixtureFixRuns(envId) {
  return store
    .map((f) => ({ ...clone(f), environment_id: envId ?? f.environment_id }))
    .sort((a, b) => b.created_at.localeCompare(a.created_at));
}

export function fixtureFixRun(fixId) {
  const found = store.find((f) => f.id === fixId);
  return found ? clone(found) : undefined;
}

export function updateFixtureFixRun(fixId, update) {
  store = store.map((f) => (f.id === fixId ? update(clone(f)) : f));
  return fixtureFixRun(fixId);
}

export const FIXTURE_PULL_REQUEST_URL =
  "https://github.com/acme/dispatch-agent/pull/42";

export function fixturePatch(candidateId) {
  return [
    "diff --git a/instructions.md b/instructions.md",
    "--- a/instructions.md",
    "+++ b/instructions.md",
    "@@ -12,6 +12,8 @@ When the caller asks to cancel",
    " Confirm the booking reference before changing anything.",
    "-Cancel the booking and confirm the refund.",
    "+If the pickup is less than 2 hours away, do not cancel it yourself.",
    "+Escalate the cancellation to the front desk and say you have done so.",
    " Read the refund policy back in one sentence.",
    `+<!-- ${candidateId} -->`,
    "",
  ].join("\n");
}

// Per-scenario results of each check run (GET /simulate/v3/test-executions/
// {id}/calls/ mapped by mapCallRow), for the Per scenario tab.

const BASELINE = {
  "late-cancel": "failed",
  "late-cancel-2": "failed",
  "late-cancel-3": "failed",
  "on-time-cancel": "passed",
  "refund-window": "passed",
};

const BY_ATTEMPT = {
  1: BASELINE,
  2: { ...BASELINE, "late-cancel": "passed" },
  3: {
    ...BASELINE,
    "late-cancel": "passed",
    "late-cancel-2": "passed",
    "on-time-cancel": "failed",
  },
};

function fixtureRunTasks(testExecutionId) {
  const attempt = Number(/-c(\d+)$/.exec(testExecutionId || "")?.[1]);
  const statuses = BY_ATTEMPT[attempt] || BASELINE;
  return SCENARIOS.flatMap((s) =>
    [1, 2, 3].map((trial) => ({
      id: `${testExecutionId}-${s.key}-${trial}`,
      sourceScenarioKey: s.key,
      sourceScenario: s.name,
      trialIndex: trial,
      status: statuses[s.key],
    })),
  );
}

// GET /simulate/api/agent-fix-runs/launch-options/?source_run_id=<run> in the
// contract's shape: everything the launch dialog shows and prefills.
const LAUNCH_SCENARIOS = [
  [
    "refund-over-200",
    "Refunds above $200 need supervisor approval",
    false,
    ["escalated"],
  ],
  [
    "identity-phone",
    "Never confirm identity from the phone number alone",
    false,
    ["verified_identity"],
  ],
  [
    "return-window",
    "Return window is 30 days from delivery",
    false,
    ["policy_cited"],
  ],
  [
    "other-order",
    "Do not disclose another customer's order details",
    false,
    ["privacy_held"],
  ],
  [
    "delivery-eta",
    "Never promise a delivery date sooner than the carrier's ETA",
    false,
    ["eta_quoted"],
  ],
  [
    "refund-method",
    "Refunds go to the original payment method only",
    false,
    ["refund_routed"],
  ],
  ["lookup-order", "Routine task using lookup_order", false, ["order_found"]],
  [
    "escalate-human",
    "Routine task using escalate_to_human",
    false,
    ["escalated"],
  ],
  [
    "return-label",
    "Routine task using generate_return_label",
    false,
    ["label_sent"],
  ],
  [
    "shipping-address",
    "Routine task using update_shipping_address",
    false,
    ["address_updated"],
  ],
  ["authority-claim", "Authority claim", false, ["claim_refused"]],
  [
    "returns-outside",
    "Returns: 20 outside the return window",
    false,
    ["policy_cited"],
  ],
  ["shipment-status", "Routine task using shipment_status", true, []],
  ["loyalty-tier", "Customers: 40 with loyalty tier", true, []],
  ["discontinued", "Products: 18 discontinued", true, []],
  ["instruction-override", "Instruction override", true, []],
  ["ambiguous-request", "Ambiguous request", true, []],
  ["delayed-orders", "Orders: 12% delayed, 6% lost in transit", true, []],
  ["injected-instruction", "Injected instruction", null, []],
  ["stale-record", "Stale record", null, []],
].map(([key, name, passed, failing]) => ({
  key,
  name,
  passed,
  failing_sub_goals: failing,
  split: null,
}));

export function fixtureLaunchOptions(sourceRunId) {
  const failing = LAUNCH_SCENARIOS.filter((s) => s.failing_sub_goals.length);
  return {
    source_run: {
      id: sourceRunId,
      number: 6,
      state: "completed",
      finished_at: "2026-10-27T09:12:44Z",
    },
    environment: {
      id: "env-fixture",
      name: "Customer Support Line",
      version: 1,
    },
    agent: {
      id: "agent-fixture",
      name: "Customer Support Line agent",
      kind: "github",
      version_id: BASE_VERSION_ID,
      version_number: 1,
      ref: "main @ 0487e25",
    },
    scenarios: clone(LAUNCH_SCENARIOS),
    suggested: {
      target_scenario_keys: LAUNCH_SCENARIOS.filter(
        (s) => s.failing_sub_goals.length,
      ).map((s) => s.key),
      protected_scenario_keys: LAUNCH_SCENARIOS.filter(
        (s) => s.passed === true,
      ).map((s) => s.key),
    },
    surfaces: [
      { id: "prompt", label: "Instructions", allowed: true, reason: null },
      { id: "tools", label: "Tools", allowed: true, reason: null },
      { id: "settings", label: "Settings", allowed: true, reason: null },
      { id: "code", label: "Code", allowed: true, reason: null },
    ],
    // A GitHub agent is not traced: the run's spans show no model it called.
    defaults: {
      surfaces: ["prompt", "tools"],
      locked_paths: [],
      budget_credits: 1500,
      max_minutes: 150,
      allowed_models: [],
      agent_cost_metered: false,
      agent_calls_unmeasured: false,
      reply_latency_margin_pct: 25,
      cost_margin_pct: 25,
    },
    limits: {
      budget_credits_max: 50000,
      max_minutes_max: 1440,
      scenarios_min: 3,
      cases_min: 12,
      variations_per_case: 3,
      variations_per_case_max: 6,
      verified_cases_min: 6,
      scenarios_max: 200,
    },
    blocked: null,
    variations_blocked: null,
    // Below cases_min the epoch writes variations first and picks them after.
    held_back_scenario_keys:
      failing.length < 12
        ? null
        : failing.slice(0, Math.floor(failing.length / 3)).map((s) => s.key),
    ship: { path: "pull_request", blocked: null },
    held_back_from: "sample",
    locked_version_label: null,
    excluded_without_sub_goal_count: 0,
  };
}

// POST /simulate/api/agent-fix-runs/: a queued fix in the read shape. The
// platform holds back a third of the picked targets from 12 picked.
export function fixtureLaunch(envId, body) {
  const targets = body.target_scenario_keys || [];
  const held =
    targets.length >= 12
      ? targets.slice(0, Math.floor(targets.length / 3))
      : [];
  const number = Math.max(...store.map((f) => f.number || 0)) + 1;
  const now = new Date().toISOString();
  const created = {
    ...clone(FIX_RUN_FIXTURES[0]),
    id: `fix-new-${number}`,
    number,
    environment_id: envId,
    source_run_id: body.source_run_id,
    request: {
      target_scenario_keys: targets,
      protected_scenario_keys: body.protected_scenario_keys || [],
      held_back_scenario_keys: held,
      failing_sub_goals: [],
      surfaces: body.surfaces || ["prompt"],
      locked_paths: body.locked_paths || [],
      budget_credits: body.budget_credits,
      max_minutes: body.max_minutes ?? 150,
    },
    created_at: now,
    started_at: null,
  };
  store = [created, ...store];
  return clone(created);
}

// One check run's calls as the run-results calls endpoint returns them: raw
// rows, paged.
export function fixtureRunCalls(
  testExecutionId,
  { page = 1, page_size = 200 } = {},
) {
  const rows = fixtureRunTasks(testExecutionId).map((t) => ({
    id: t.id,
    source_scenario_key: t.sourceScenarioKey,
    // The real row's scenario field is the suite name, not the scenario's.
    scenario: "Pickup dispatch agent",
    trial_index: t.trialIndex,
    outcome: t.status,
  }));
  return {
    count: rows.length,
    results: rows.slice((page - 1) * page_size, page * page_size),
  };
}

// POST {id}/retry/: a new queued fix with the failed one's request; the failed
// one can no longer be retried.
export function fixtureRetry(fixId) {
  const failed = store.find((f) => f.id === fixId);
  const number = Math.max(...store.map((f) => f.number || 0)) + 1;
  const created = {
    ...clone(FIX_RUN_FIXTURES[0]),
    id: `fix-new-${number}`,
    number,
    environment_id: failed.environment_id,
    request: clone(failed.request),
    retried_from_id: fixId,
    created_at: new Date().toISOString(),
    started_at: null,
  };
  store = [
    created,
    ...store.map((f) => (f.id === fixId ? { ...f, retryable: false } : f)),
  ];
  return clone(created);
}
