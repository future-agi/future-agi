// Stubbed responses for SIM-E2E-050, in the agent-fix-runs and launch-options
// contracts' shapes. No imports, so both suites can read it: the flow serves these
// from the browser, and frontend/src/api/simulate-environments/__tests__/epochsPageStubs.test.ts
// parses every one with the generated zod (frontend/src/generated/api-contracts/api.zod.ts),
// so a contract change fails the frontend suite instead of leaving these stale.

type Json = Record<string, unknown>;

export type Env = {
  id: string;
  name: string;
  agent: string;
  agentType: "voice" | "chat";
};

// The prebuilt template env-voice-support: the workspace opens its epoch pages without
// a built environment (as SIM-E2E-007, 008 and 041 use it). The contract's environment
// ids are UUIDs; the frontend parse swaps this one id.
export const ENV_A: Env = {
  id: "env-voice-support",
  name: "Customer Support Line",
  agent: "Customer Support Line agent",
  agentType: "voice",
};
// Only listed, never opened: no flow step visits it.
export const ENV_B: Env = {
  id: "5b1c7e2a-3d4f-4a6b-9c8d-1e2f3a4b5c6d",
  name: "Booking Assistant",
  agent: "Booking Assistant agent",
  agentType: "chat",
};

const AGENT_VERSION_ID = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d";
const CANDIDATE_VERSION_ID = "2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e";
// The newest run of ENV_A, which New epoch starts from.
export const SOURCE_RUN_ID = "4d5e6f7a-8b9c-4d0e-9f1a-3b4c5d6e7f80";
export const SOURCE_RUN_NUMBER = 6;

// One epoch's UUIDs, minted by the flow.
export type Ids = { epoch: string; candidate: string };

// One epoch Ready for review, whole: AgentFixRunSerializer's read shape
// (futureagi/simulate/serializers/agent_fix.py), as SIM-E2E-041 serves its epoch. The
// list rows and the epoch page's own read are the same object.
export function epoch(
  ids: Ids,
  number: number,
  env: Env,
  createdAt: string,
): Json {
  return {
    id: ids.epoch,
    number,
    mode: "epoch",
    baseline_run: {
      id: SOURCE_RUN_ID,
      run_id: null,
      number: SOURCE_RUN_NUMBER,
      agent_version_id: AGENT_VERSION_ID,
      agent_version_label: "v1",
      agent_version_number: 1,
    },
    checked_version: null,
    environment_id: env.id,
    environment: {
      name: env.name,
      version: 1,
      default_agent_version_id: AGENT_VERSION_ID,
    },
    source_run_id: SOURCE_RUN_ID,
    source_run_number: SOURCE_RUN_NUMBER,
    base_agent_version_id: AGENT_VERSION_ID,
    agent: {
      name: env.agent,
      kind: "archive",
      version_id: AGENT_VERSION_ID,
      version_number: 1,
      ref: null,
    },
    state: "ready",
    stage: "Done",
    step: "done",
    plan: {
      target: 1,
      held_back: 1,
      must_pass: 0,
      protected: 0,
      max_candidates: 4,
      repeats: 3,
      baseline_spread_pts: 10,
    },
    diagnosis: { causes: ["It answers before it looks up the order"] },
    request: {
      target_scenario_keys: ["late-cancel"],
      protected_scenario_keys: [],
      held_back_scenario_keys: ["early-cancel"],
      failing_sub_goals: ["escalated"],
      surfaces: ["prompt"],
      locked_paths: [],
      budget_credits: 1500,
      max_minutes: 150,
      outside_candidate: null,
    },
    spent_credits: 480,
    committed_credits: 480,
    report: {
      ending: "ready",
      summary: "Ready for review.",
      winner_candidate_id: ids.candidate,
    },
    failure: null,
    retried_from_id: null,
    retryable: false,
    continuable: false,
    lineage_spent_credits: 480,
    lineage_budget_credits: 1500,
    estimated_seconds_remaining: null,
    notify_me: false,
    agent_moved_on: false,
    current_agent_version: {
      id: AGENT_VERSION_ID,
      version_number: 1,
      label: "v1",
      ref: null,
    },
    closed_as: null,
    closed_at: null,
    closed_by: null,
    recheck_preview: null,
    attempt_of_id: null,
    counted: null,
    limited_validation: true,
    held_back_verified_min: 7,
    issue: null,
    from_issue: false,
    flaky_protected_text: [],
    scenario_names: {},
    // No check runs: the page then reads no run's calls, which this flow does not stub.
    check_runs: [],
    candidates: [
      {
        id: ids.candidate,
        attempt: 1,
        agent_version_id: CANDIDATE_VERSION_ID,
        version_number: 2,
        summary: "Look the order up before answering.",
        outcome: "winner",
        verdict: {
          accepted: true,
          reason: "passed every check",
          target_pass_rate: [0, 1],
          held_back_pass_rate: [0, 1],
          must_pass_regressions: [],
          must_pass_within_noise: [],
          tiers: [],
        },
        check_runs: [],
        cost_credits: null,
        pull_request_url: "",
        wording: {
          headline: "Target pass rate 0% → 100%. No must-pass scenario broke.",
          must_pass: "No must-pass scenario broke.",
          must_pass_broken: 0,
          changes: "Changes instructions.md: 3 lines added, 1 removed.",
          caveats: [],
        },
      },
    ],
    started_at: createdAt,
    finished_at: createdAt,
    created_at: createdAt,
  };
}

// GET /simulate/api/agent-fix-runs/: AgentFixRunListSerializer, one page. The
// environment_counts are, for each environment on the page, its epochs across every page;
// the environments are every one that has an epoch, whatever the page or filter.
export function epochList(results: Json[], environments: Env[]): Json {
  const environment_counts: Record<string, number> = {};
  results.forEach((r) => {
    const id = r.environment_id as string;
    environment_counts[id] = (environment_counts[id] ?? 0) + 1;
  });
  return {
    count: results.length,
    next: null,
    previous: null,
    total_pages: 1,
    current_page: 1,
    results,
    environment_counts,
    environments: environments.map((e) => ({
      id: e.id,
      name: e.name,
      agent_type: e.agentType,
    })),
  };
}

// GET /simulate/api/agent-fix-runs/launch-options/: AgentFixLaunchOptionsSerializer,
// for ENV_A's newest run, with twelve failing cases (as many as an epoch needs) and
// three that passed.
export const FAILING = Array.from(
  { length: 12 },
  (_, i) => `case-${String(i + 1).padStart(2, "0")}`,
);
export const PASSING = ["shipment-status", "loyalty-tier", "discontinued"];
export function launchOptions(): Json {
  return {
    source_run: {
      id: SOURCE_RUN_ID,
      number: SOURCE_RUN_NUMBER,
      state: "completed",
      finished_at: "2026-11-14T09:20:00Z",
    },
    environment: { id: ENV_A.id, name: ENV_A.name, version: 1 },
    agent: {
      name: ENV_A.agent,
      kind: "archive",
      version_id: AGENT_VERSION_ID,
      version_number: 1,
      ref: null,
    },
    scenarios: [
      ...FAILING.map((key) => ({
        key,
        name: key,
        passed: false,
        failing_sub_goals: ["escalated"],
        evidence_import_id: null,
        split: null,
      })),
      ...PASSING.map((key) => ({
        key,
        name: key,
        passed: true,
        failing_sub_goals: [],
        evidence_import_id: null,
        split: null,
      })),
    ],
    suggested: {
      target_scenario_keys: FAILING,
      protected_scenario_keys: PASSING,
    },
    surfaces: [
      { id: "prompt", label: "Instructions", allowed: true, reason: null },
      { id: "tools", label: "Tools", allowed: true, reason: null },
      { id: "settings", label: "Settings", allowed: true, reason: null },
      {
        id: "code",
        label: "Code",
        allowed: false,
        reason: "Only a GitHub agent can change its code.",
      },
    ],
    defaults: {
      surfaces: ["prompt"],
      budget_credits: 1500,
      max_minutes: 150,
      allowed_models: ["gpt-4o-mini"],
      agent_cost_metered: true,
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
      verified_cases_min: 6,
      scenarios_max: 200,
    },
    blocked: null,
    variations_blocked: null,
    held_back_scenario_keys: FAILING.slice(0, 4),
    ship: { path: "make_default", blocked: null },
    held_back_from: "sample",
    locked_version_label: null,
  };
}

// GET /simulate/api/harness-environments/ (the Environment menu and each row's agent
// type) and with agent_definition_id (the New epoch drawer's environments of one agent):
// only the fields the Epochs page reads. Not contract-checked: the list's own contract
// is the harness environments' (HarnessEnvironmentSerializer), whose other fields
// this page never reads.
export const environmentRow = (
  env: Env,
  lastRun: { id: string; number: number } | null,
): Json => ({
  id: env.id,
  name: env.name,
  agent_type: env.agentType,
  status: "completed",
  epoch_pickable: true,
  created_at: "2026-11-01T09:00:00Z",
  last_run: lastRun
    ? { test_execution_id: lastRun.id, run_number: lastRun.number }
    : null,
});

// GET /simulate/agent-definitions/ (the New epoch drawer's Agent menu), in the
// paginated envelope the server sends: only what mapConnectedAgent
// (frontend/src/api/agents/connectedAgents.js) reads.
export const AGENT_ID = "6c2d8f3b-4e5a-4b7c-8d9e-2f3a4b5c6d7e";
export const agentRow = (env: Env): Json => ({
  id: AGENT_ID,
  agent_name: env.agent,
  agent_type: env.agentType,
  source: "archive",
  environment_count: 1,
  environments: [{ id: env.id, name: env.name }],
  created_at: "2026-11-01T08:00:00Z",
});
