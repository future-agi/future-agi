/* The scenarios of an environment: list, coverage and recent runs. */
import {
  coverageScenarioFixture,
  queryScenarioFixture,
} from "src/api/simulate-environments/_fixtures/scenariosFixtures";
import { on, reply } from "../../router";
import { newestFirst } from "../world/environments";
import { membersOf } from "../world/members";
import { runResults, defaultsOf, pin, withEnv } from "./shared";
import { personaOf } from "./environments";

const OUTCOME = { passed: "passed", failed: "failed", flaky: "flaky" };

const runsOf = (env, key) =>
  newestFirst(env.runs)
    .filter((run) => run.state !== "running")
    .flatMap((run) => {
      const row = runResults(env, run).rows.find((one) => one.key === key);
      if (!row || !OUTCOME[row.result]) return [];
      const suite = pin(env, "suite", run.suite);
      return [
        {
          test_execution_id: run.id,
          run_number: run.n,
          outcome: OUTCOME[row.result],
          passed_trials: row.passed,
          failed_trials: row.scored - row.passed,
          inconclusive_trials: 0,
          total_trials: row.trials.length,
          suite_version_id: suite?.id ?? null,
          suite_version_label: suite?.label ?? null,
          agent_version_label: `v${run.agent}`,
          stale: run.suite !== defaultsOf(env).suite,
          completed_at: run.completedAt,
          trials: row.trials.map((one) => ({
            trial_index: one.trial_index,
            call_execution_id: one.id,
            outcome: one.outcome,
            comparable: true,
          })),
        },
      ];
    });

const addedIn = (env, scenario) =>
  env.suiteVersions.find((one) => (one.size ?? 0) >= scenario.number) ??
  env.suiteVersions.at(-1);

const rowOf = (env, scenario) => {
  const recent = runsOf(env, scenario.key)
    .slice(0, 5)
    .map(({ trials: _trials, ...rest }) => rest);
  const added = addedIn(env, scenario);
  return {
    id: scenario.id,
    scenario_id: scenario.id,
    scenario_key: scenario.key,
    number: scenario.number,
    name: scenario.name,
    use_case: scenario.useCase,
    instruction: scenario.situation,
    branch: null,
    tests: scenario.outcome,
    persona: personaOf(scenario.persona, scenario.opening),
    coverage: {
      task: scenario.useCase,
      counterparty: scenario.persona.name,
      disposition: scenario.persona.personality,
      interface: env.type,
      interaction: null,
      overlay:
        scenario.useCase === "Pushing past the policy" ? "Pressure" : "Plain",
      overlay_vector: null,
      overlay_intensity: null,
    },
    sub_goals: scenario.subGoals.map((goal) => goal.what),
    actors: [],
    faults: [],
    door_problem: null,
    keywords: [],
    background_noise: null,
    max_turns: 30,
    status: recent[0]?.outcome ?? "ready",
    call_execution_id: null,
    suite: "regression",
    tags: scenario.mustPass ? ["must pass"] : [],
    group: scenario.useCase,
    lifecycle: {
      state: "active",
      reason: null,
      held_by: null,
      reason_text: null,
      warning: null,
      warning_text: null,
      legacy: false,
      proof: null,
      sources: [],
      source_changed: [],
      source_changed_version: null,
      source_changed_version_id: null,
      must_pass: scenario.mustPass,
      negative_controls: [],
    },
    recent_runs: recent,
    provenance_source: added?.n === 1 ? "derived" : "manual",
    added_at: added?.at ?? env.createdAt,
    named_suites: [],
    quality_review: null,
  };
};

const membersFor = (env, query) => {
  const picked = env.suiteVersions.find(
    (one) => one.id === query.suite_version_id,
  );
  return membersOf(env, picked?.n ?? defaultsOf(env).suite);
};

const list = withEnv((env, { query }) => {
  const page = queryScenarioFixture(
    query,
    membersFor(env, query).map((one) => rowOf(env, one)),
  );
  return {
    ...page,
    // The fixture offers a blank choice for a scenario with no branch.
    fields: page.fields.map((field) => ({
      ...field,
      ...(field.choices && { choices: field.choices.filter(Boolean) }),
    })),
    scenario_editing: {
      persona_choices: {},
      noise_choices: [],
      ...page.scenario_editing,
    },
    level_labels: {},
  };
});

const coverage = withEnv((env, { query }) =>
  coverageScenarioFixture(
    query,
    membersFor(env, query).map((one) => rowOf(env, one)),
  ),
);

const runs = withEnv((env, { params }) => {
  if (!env.scenarios.some((one) => one.key === params.key)) {
    return reply(404, { detail: "This scenario was not found." });
  }
  return {
    scenario_key: params.key,
    runs: runsOf(env, params.key),
    truncated: false,
  };
});

const revisions = withEnv((env, { params }) => {
  const edits = env.suiteVersions.filter((one) =>
    one.edited.includes(params.key),
  );
  return {
    scenario_key: params.key,
    revisions: edits.map((one) => ({
      version_label: one.label,
      at: one.at,
      summary: one.summary,
    })),
  };
});

export const scenarioRoutes = [
  on("get /simulate/api/harness-jobs/{id}/scenarios/", list),
  on("get /simulate/api/harness-jobs/{id}/scenarios/coverage/", coverage),
  on("get /simulate/api/harness-environments/{id}/scenarios/{key}/runs/", runs),
  on(
    "get /simulate/api/harness-environments/{id}/scenarios/{key}/revisions/",
    revisions,
  ),
];
