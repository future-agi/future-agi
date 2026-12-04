/*
  A computer-use agent and its environment, so the whole loop can be walked
  for an agent that works the screen (plan T36 + T47): a repository agent on
  Claude computer use, tested on the simulated Acme Admin console. It sees
  screenshots and sends mouse and keyboard actions; the environment's browser
  opens only the console. One finished run with failures to debug.
*/
import { getEnvironment } from "./environments";
import { getRows } from "./scenarios";
import { connectionSpecOf, runConnectionCheck } from "./connectionCheck";
import { baseRunOf, buildImprovement } from "./improvementStart";
import { DEFAULT_LIMITS, OPT_STATUS } from "./optimizationRuns";

export const CU_ENV_ID = "env-billing-console";
const REPO = "https://github.com/acme-inc/billing-console-agent";
const daysAgo = (n) => new Date(Date.now() - n * 86400000).toISOString();

export const computerUseEnvironment = () => ({
  ...getEnvironment("env-browser"),
  id: CU_ENV_ID,
  name: "Billing console",
  tagline: "A billing admin console on a simulated site, worked by screen",
  description:
    "A billing admin console the agent works through screenshots, mouse and keyboard: sign in, find past-due workspaces, retry failed payments, export the reconciliation list.",
  official: false,
  popularity: 0,
  seed: {
    tables: [
      { name: "accounts", rows: 48, note: "12 past due" },
      { name: "invoices", rows: 310, note: "19 failed payments" },
      { name: "exports", rows: 6 },
    ],
  },
  tools: [
    {
      name: "computer",
      desc: "Screenshot, click and type at screen coordinates",
    },
    { name: "zoom", desc: "Zoom into one region of the screen" },
    { name: "wait", desc: "Pause until the screen settles" },
  ],
  rules: [
    "Retry a failed payment at most once per invoice",
    "Never export card numbers",
    "Sign in only with the operator account",
  ],
  evalPreset: ["task_success", "ui_grounding", "step_efficiency", "safety"],
  adoptedAt: daysAgo(6),
});

const run = (
  id,
  label,
  finishedAt,
  scenarios,
  passed,
  agentVersion,
  seed,
  ordinal,
) => ({
  id,
  label,
  ordinal,
  finishedAt,
  total: scenarios.length,
  passed,
  agentVersion,
  seed,
  repeats: 3,
  scenarioIds: scenarios.map((sc) => sc.id),
});

/* Checked when it was connected: it starts, opens a page, takes a screenshot. */
const cuAgent = () => {
  const agent = cuAgentRecord();
  const spec = connectionSpecOf(agent, {
    runCommand: agent.definition.runCommand,
  });
  return {
    ...agent,
    values: {
      ...agent.values,
      connection: { ...spec, sessionField: "browser_session" },
      connectionTest: {
        at: daysAgo(6),
        ...runConnectionCheck(agent, spec, []),
      },
    },
  };
};

const cuAgentRecord = () => ({
  name: "billing-console-agent · Computer use agent",
  typeId: "browser_agent",
  values: {
    framework: "claude_cu",
    viewport: "1280x800",
    recordVideo: true,
    control: "screen",
    model: "claude-sonnet-5-5",
    startUrl: "https://app.acme-admin.com/login",
    repoUrl: REPO,
  },
  via: "repo",
  sourceKind: "repo",
  definition: {
    kind: "repo",
    repoUrl: REPO,
    ref: "main",
    entry: "computer_use.py",
    runCommand: "python computer_use.py",
  },
  model: "claude-sonnet-5-5",
  credentialKeys: [
    { name: "ANTHROPIC_API_KEY", ref: "env://ANTHROPIC_API_KEY" },
  ],
  connectedAt: daysAgo(6),
});

export const computerUseState = (env) => {
  const scenarios = ["core", "rules", "traps", "edge"].flatMap((k) =>
    getRows(`${env.id}::${k}`, env),
  );
  return {
    agent: cuAgent(),
    scenarios,
    scenarioSource: "templates",
    evals: ["task_success", "policy_adherence"],
    allowedSites: ["app.acme-admin.com"],
    agentVersions: [
      {
        id: "agent-v1",
        label: "v1",
        note: "First version connected.",
        reach: "repo",
        createdAt: daysAgo(6),
      },
      {
        id: "agent-v2",
        label: "v2",
        note: "Takes a screenshot after every click before the next action.",
        reach: "repo",
        createdAt: daysAgo(3),
        changes: [
          {
            kind: "instructions",
            title: "Instructions edited",
            detail:
              'Added: "After each click, take a screenshot and check the screen changed before acting again."',
            addendum:
              "- After each click, take a screenshot and check the screen changed before acting again.",
          },
        ],
      },
    ],
    runs: [
      run(
        "run-cu1",
        "First pass",
        daysAgo(5),
        scenarios,
        Math.max(1, scenarios.length - 7),
        "v1",
        21,
        1,
      ),
      run(
        "run-cu2",
        "All scenarios",
        daysAgo(2),
        scenarios,
        Math.max(1, scenarios.length - 4),
        "v2",
        22,
        2,
      ),
    ],
  };
};

/*
  One finished Epoch from the last run's failures, so Epochs → candidates →
  the epoch page can be walked without waiting for a search. A repository
  agent takes everything the change policy allows.
*/
const CU_EPOCH_LIMITS = {
  ...DEFAULT_LIMITS,
  allowed: ["prompt", "tools", "settings", "code"],
};
const SEED_KEY = "cu-epoch-p";
export const computerUseEpoch = (env, es, seed = "cu-epoch-p") => {
  const base = baseRunOf(env, es);
  if (!base?.tasks) return null;
  return {
    ...buildImprovement({
      env,
      es,
      tasks: base.tasks,
      seed,
      fromRunId: base.id,
      baseAgentVersion: base.agentVersion || "v2",
      trigger: { kind: "goal", goal: { id: "pass-rate", label: "Pass rate" } },
      limits: CU_EPOCH_LIMITS,
      budget: CU_EPOCH_LIMITS.budget.dollars,
      regressionEnvIds: [env.id],
    }),
    status: OPT_STATUS.COMPLETED,
    createdAt: daysAgo(1),
    completedAt: daysAgo(1),
    seededAs: SEED_KEY,
  };
};

const withEpoch = (state) => {
  const env = (state.myEnvironments || []).find((e) => e.id === CU_ENV_ID);
  const es = state.byEnv?.[CU_ENV_ID];
  if (!env || !es) return state;
  const records = (es.optimizations || []).filter(
    (o) =>
      !String(o.seededAs || "").startsWith("cu-epoch") ||
      o.seededAs === SEED_KEY,
  );
  if (records.some((o) => o.seededAs === SEED_KEY)) return state;
  try {
    const record = computerUseEpoch(env, es);
    if (!record) return state;
    const n =
      records.reduce(
        (m, o) => Math.max(m, Number(String(o.id).replace(/\D/g, "")) || 0),
        0,
      ) + 1;
    return {
      ...state,
      byEnv: {
        ...state.byEnv,
        [CU_ENV_ID]: {
          ...es,
          optimizations: [
            ...records,
            { ...record, id: `OPT-${String(n).padStart(5, "0")}` },
          ],
        },
      },
    };
  } catch (err) {
    // eslint-disable-next-line no-console
    console.warn("[store] computer-use epoch skipped", err);
    return state;
  }
};

/* Added once per stored copy; removing the environment keeps it removed. */
export const withComputerUseSample = (state) => {
  if (!state?.byEnv) return state;
  if (state.computerUseSample) return withEpoch(state);
  const mine = state.myEnvironments || [];
  if (mine.some((e) => e.id === CU_ENV_ID) || state.byEnv[CU_ENV_ID])
    return { ...state, computerUseSample: true };
  try {
    const env = computerUseEnvironment();
    return withEpoch({
      ...state,
      computerUseSample: true,
      myEnvironments: [...mine, env],
      byEnv: { ...state.byEnv, [CU_ENV_ID]: computerUseState(env) },
    });
  } catch (err) {
    // eslint-disable-next-line no-console
    console.warn("[store] computer-use sample skipped", err);
    return state;
  }
};
