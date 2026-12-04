/*
  Training runs on a locked environment (RL access tab).

  A trainer connects to the endpoint and runs attempts on the train split.
  Each attempt is one scenario played once: it ends Complete, at the Step
  limit, Cancelled or with a Grading error. The reward is 1 if the scenario
  passed, 0 if it failed, and none at all when it was not graded — never 0.
  Everything here is deterministic: the same environment and the same locked
  release always give the same runs.
*/
import { RL_SCALE } from "./release";

/* ── seeded numbers ──────────────────────────────────────────────────────── */

const hashOf = (s) => {
  let h = 2166136261;
  const str = String(s);
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
};

/** A small seeded generator: the same seed always gives the same sequence. */
export const rngOf = (seed) => {
  let a = hashOf(seed);
  return () => {
    a += 0x6d2b79f5;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
};

/* ── names ───────────────────────────────────────────────────────────────── */

export const RL_WAYS = {
  agent: "Your agent",
  model: "Your model",
};

/** Attempt statuses a trainer sees. */
export const ATTEMPT_STATUSES = [
  "Complete",
  "Step limit",
  "Cancelled",
  "Grading error",
];

/** The environment's name in URLs and commands. */
export const envSlugOf = (env) =>
  String(env?.id || env?.name || "environment").replace(/^env-/, "");

export const rlEndpointOf = (env) =>
  `https://api.futureagi.com/simulate/api/rl/v1/${envSlugOf(env)}`;

/** The trainer key a person sees: only its masked form is ever kept. */
export const keyIsMasked = (k) => /•/.test(String(k?.masked || ""));

/** What "Check key" says: it works on the train split, costs no credits. */
export const keyCheckOf = (envState) => {
  const train = splitCount(envState, "train");
  return { ok: true, split: "train", tasks: train };
};

const splitCount = (envState, which) =>
  envState?.lockedRelease?.splits?.[which]?.length || 0;

/* ── the commands a trainer runs ─────────────────────────────────────────── */

export const RL_DRIVES = [
  { id: "whole_agent", label: "Your agent drives" },
  { id: "train_my_model", label: "Our agent calls your model" },
];

export const rlCommandOf = (drive, env, runName = "my-first-run") => {
  const slug = envSlugOf(env);
  if (drive === "train_my_model") {
    return [
      "curl -X POST https://api.futureagi.com/simulate/api/rl/v1/runs \\",
      '  -H "X-API-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" \\',
      `  -d '{"env_name": "${slug}", "trials": 20, "policy": {"base_url": "https://your-model.example.com/v1", "api_key": "…"}}'`,
    ].join("\n");
  }
  return [
    "pip install agent-learning-kit",
    "export FI_API_KEY=… FI_SECRET_KEY=…   # RL trainer key",
    `python examples/rl_reference_trainer.py --env ${slug} --run "${runName}"`,
  ].join("\n");
};

/* ── the failures a scenario can end on ──────────────────────────────────── */

const toolsOf = (env) => {
  const names = (env?.tools || []).map((t) => t.name).filter(Boolean);
  return names.length ? names : ["lookup_order", "issue_refund"];
};

const shortTool = (name) => String(name).split(".").pop();

/* The check a failed attempt did not meet. */
const failureOf = (env, rand) => {
  const tools = toolsOf(env);
  const tool = shortTool(tools[Math.floor(rand() * tools.length)]);
  const other = shortTool(tools[Math.floor(rand() * tools.length)]);
  const options = [
    `${tool} not called`,
    `Wrong arguments to ${tool}`,
    other !== tool ? `${tool} called before ${other}` : `${tool} called twice`,
    "Asked for details it already had",
  ];
  return options[Math.floor(rand() * options.length)];
};

/* ── runs ────────────────────────────────────────────────────────────────── */

const HOUR = 3600 * 1000;

/* Four runs, oldest first: your agent, then three model checkpoints. */
const RUN_SPECS = [
  {
    key: "agent",
    name: "support-agent@a41f",
    way: "agent",
    status: "Done",
    base: 0.22,
    end: 0.43,
    at: 0.1,
    perScenario: 20,
  },
  {
    key: "ckpt-10",
    name: "qwen-ckpt-10",
    way: "model",
    status: "Done",
    base: 0.24,
    end: 0.4,
    at: 0.3,
    perScenario: 20,
  },
  {
    key: "ckpt-11",
    name: "qwen-ckpt-11",
    way: "model",
    status: "Done",
    base: 0.3,
    end: 0.5,
    at: 0.5,
    perScenario: 20,
  },
  {
    key: "ckpt-12",
    name: "qwen-ckpt-12",
    way: "model",
    status: "Running",
    base: 0.4,
    end: 0.66,
    at: 0.92,
    perScenario: 20,
    progress: 0.55,
  },
];

const SERIES_POINTS = 9;

const trainIdsOf = (envState) => envState?.lockedRelease?.splits?.train || [];

const titleOfScenario = (envState, id) =>
  (envState?.scenarios || []).find((s) => s.id === id)?.title || id;

/** Passed over scored — an attempt with no reward is not in the count. */
export const passRateOf = (attempts) => {
  const scored = attempts.filter((a) => a.reward != null);
  if (!scored.length) return { passed: 0, scored: 0, rate: null };
  const passed = scored.filter((a) => a.reward === 1).length;
  return { passed, scored: scored.length, rate: passed / scored.length };
};

const seriesOf = (attempts, points = SERIES_POINTS) => {
  const out = [];
  const size = Math.max(1, Math.ceil(attempts.length / points));
  for (let i = 0; i < attempts.length; i += size) {
    const { rate } = passRateOf(attempts.slice(i, i + size));
    if (rate != null) out.push(rate);
  }
  return out;
};

const buildRun = (env, envState, spec, now, index) => {
  const lockedAt = Date.parse(envState.lockedRelease.at) || 0;
  const train = trainIdsOf(envState);
  const run = `${env?.id}:${spec.key}`;
  const total = train.length * spec.perScenario;
  const count = Math.round(total * (spec.progress || 1));
  const difficulty = Object.fromEntries(
    train.map((id) => [id, (rngOf(`${run}:d:${id}`)() - 0.5) * 0.5]),
  );
  const failedChecks = {};
  const attempts = [];
  for (let n = 1; n <= count; n += 1) {
    const scenarioId = train[(n - 1) % train.length];
    const rand = rngOf(`${run}:a:${n}`);
    const t = count > 1 ? (n - 1) / (count - 1) : 1;
    const p = Math.min(
      0.97,
      Math.max(
        0.03,
        spec.base + (spec.end - spec.base) * t + difficulty[scenarioId],
      ),
    );
    const u = rand();
    let status;
    let reward;
    if (u < 0.035) {
      status = "Cancelled";
      reward = null;
    } else if (u < 0.06) {
      status = "Grading error";
      reward = null;
    } else if (rand() < p) {
      status = "Complete";
      reward = 1;
    } else {
      status = rand() < 0.35 ? "Step limit" : "Complete";
      reward = 0;
    }
    const failure =
      reward === 0 ? failureOf(env, rngOf(`${run}:f:${n}`)) : null;
    if (failure) {
      failedChecks[scenarioId] = failedChecks[scenarioId] || {};
      failedChecks[scenarioId][failure] =
        (failedChecks[scenarioId][failure] || 0) + 1;
    }
    attempts.push({
      id: `${spec.key}-${n}`,
      n,
      scenarioId,
      title: titleOfScenario(envState, scenarioId),
      status,
      reward,
      failure,
      credits: RL_SCALE.creditsPerSession,
    });
  }
  const perScenario = train.map((id) => {
    const rows = attempts.filter((a) => a.scenarioId === id);
    const { passed } = passRateOf(rows);
    const checks = Object.entries(failedChecks[id] || {}).sort(
      (a, b) => b[1] - a[1],
    );
    return {
      id,
      title: titleOfScenario(envState, id),
      passed,
      scored: rows.filter((a) => a.reward != null).length,
      total: rows.length,
      last20: rows.slice(-20).map((a) => a.reward),
      topFailure: checks[0]?.[0] || null,
    };
  });
  const { passed, scored, rate } = passRateOf(attempts);
  /* Spread between the lock and now, never later than a few minutes ago. */
  const span = Math.max(now - lockedAt, 3 * HOUR);
  const startedAt = Math.min(
    lockedAt + span * spec.at,
    now - (RUN_SPECS.length - index) * 4 * 60000,
  );
  return {
    id: spec.key,
    name: spec.name,
    way: spec.way,
    status: spec.status,
    startedAt: new Date(startedAt).toISOString(),
    attempts,
    attemptCount: attempts.length,
    passed,
    scored,
    passRate: rate,
    notScored: attempts.length - scored,
    credits: attempts.reduce((n, a) => n + a.credits, 0),
    series: seriesOf(attempts),
    perScenario,
  };
};

/** Training runs on the locked train split, newest first. None until locked. */
export const rlRunsOf = (env, envState, now = Date.now()) => {
  if (!envState?.lockedRelease || !trainIdsOf(envState).length) return [];
  return RUN_SPECS.map((s, i) => buildRun(env, envState, s, now, i)).sort(
    (a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt),
  );
};

/** The run before this one — same way in first, then any older run. */
export const previousRunOf = (runs, run) => {
  if (!run) return null;
  const older = runs.filter(
    (r) => Date.parse(r.startedAt) < Date.parse(run.startedAt),
  );
  return older.find((r) => r.way === run.way) || older[0] || null;
};

/** Percentage points between two pass rates, or null when either is missing. */
export const deltaPts = (a, b) =>
  a == null || b == null ? null : Math.round((a - b) * 100);

/** Per-scenario pass rates, this run against another. */
export const compareScenarios = (a, b) =>
  a.perScenario.map((s) => {
    const o = b?.perScenario.find((x) => x.id === s.id);
    const rate = s.scored ? s.passed / s.scored : null;
    const was = o && o.scored ? o.passed / o.scored : null;
    return { ...s, rate, was, delta: deltaPts(rate, was) };
  });

/* ── replay ──────────────────────────────────────────────────────────────── */

const CUSTOMER_FOLLOWUPS = [
  "Yes, that's right.",
  "Can you check it again? I'm not sure it went through.",
  "Okay, and is there anything else I need to do?",
];

const argsOf = (tool, rand) => {
  const id = 1000 + Math.floor(rand() * 9000);
  const key = /card|account|identity/.test(tool)
    ? "account_id"
    : /order|refund/.test(tool)
      ? "order_id"
      : "customer_id";
  return `{"${key}": "${key.slice(0, 1).toUpperCase()}-${id}"}`;
};

/**
 * One attempt's replay: what the simulated person said, each tool call with
 * its arguments and result, the model's replies, then the result.
 * { steps: [{ n, who, text, tool?, result?, failing? }], reward, failedCheck, version }
 */
export const replayOf = (env, run, attempt) => {
  const rand = rngOf(`${env?.id}:${run.id}:r:${attempt.id}`);
  const tools = toolsOf(env);
  const failed = attempt.reward === 0;
  const calls = 1 + Math.floor(rand() * Math.min(3, tools.length));
  const steps = [];
  const add = (s) => steps.push({ n: steps.length + 1, ...s });
  add({
    who: "customer",
    text: `Hi, I need help with this: ${String(attempt.title).replace(/\.$/, "")}.`,
  });
  /* The replay shows the failure the attempt is scored on: the step that
     broke the check is the one marked, so the Result row and the red step agree. */
  const failure = failed ? String(attempt.failure || "") : "";
  const short = tools.map(shortTool);
  /* "Wrong arguments to X" names X last; "X called twice / before Y" names X first. */
  const named = /^Wrong arguments/.test(failure)
    ? short.find((t) => failure.endsWith(` ${t}`))
    : short.find((t) => failure.startsWith(`${t} `));
  /* "X called before Y": Y must not appear before the failing X call. */
  const after = (failure.match(/ called before (\S+)$/) || [])[1] || null;
  const kind = !failed
    ? null
    : /^Wrong arguments/.test(failure)
      ? "args"
      : / called twice$/.test(failure)
        ? "twice"
        : / called before /.test(failure)
          ? "order"
          : / not called$/.test(failure)
            ? "missing"
            : "asked";
  const toolCall = kind === "args" || kind === "twice" || kind === "order";
  for (let i = 0; i < calls; i += 1) {
    const lastCall = i === calls - 1;
    /* "X called before Y": the first call is the one that broke the order. */
    const failAt = kind === "order" ? 0 : calls - 1;
    const bad = failed && i === failAt;
    const pickable =
      after && i < failAt ? tools.filter((t) => shortTool(t) !== after) : tools;
    const random = pickable[Math.floor(rand() * pickable.length)] || tools[0];
    const tool =
      toolCall && named && (bad || (kind === "twice" && i === calls - 2))
        ? named
        : random;
    const failingCall = bad && toolCall;
    add({
      who: "tool",
      tool: shortTool(tool),
      text: `${shortTool(tool)}(${argsOf(tool, rand)})`,
      result:
        failingCall && kind === "args"
          ? `error: invalid arguments`
          : `{"ok": true}`,
      failing: failingCall,
    });
    add({
      who: "model",
      text:
        bad && kind === "asked"
          ? "Could you confirm your account number and date of birth?"
          : bad && kind === "args"
            ? "I wasn't able to complete that. Could you confirm the details?"
            : "Done. I've checked that for you.",
      failing: bad && !toolCall,
    });
    if (!lastCall)
      add({
        who: "customer",
        text: CUSTOMER_FOLLOWUPS[
          Math.floor(rand() * CUSTOMER_FOLLOWUPS.length)
        ],
      });
  }
  if (attempt.status === "Step limit")
    add({ who: "model", text: "Still working on it…" });
  const text =
    attempt.reward === 1
      ? "Passed"
      : attempt.reward === 0
        ? "Failed"
        : attempt.status === "Cancelled"
          ? "Cancelled"
          : "Grading error";
  add({
    who: "result",
    text,
    failedCheck: failed ? attempt.failure : null,
    reward: attempt.reward,
  });
  return {
    steps,
    reward: attempt.reward,
    failedCheck: failed ? attempt.failure : null,
    version: "v1",
  };
};

/** How many steps an attempt took, without building its replay. */
export const stepCountOf = (env, run, attempt) =>
  replayOf(env, run, attempt).steps.length - 1;

/** What the reward column says: 1, 0 — or Not scored, never 0. */
export const rewardTextOf = (reward) =>
  reward == null ? "Not scored" : String(reward);

/* ── logs ────────────────────────────────────────────────────────────────── */

/* The run and its tasks in the shape the sandbox log builder reads. Only the
   latest attempts are logged, so a long run stays light. */
export const LOG_ATTEMPTS = 30;

const taskOf = (a) => ({
  id: a.id,
  title: `Attempt ${a.n} · ${a.title}`,
  status: a.reward === 1 ? "passed" : "failed",
  samples: [a.reward === 1 ? "passed" : "failed"],
  durationMs: 30000 + (hashOf(a.id) % 40000),
  steps: [],
});

const runInputOf = (run, env) => {
  const live = run.status === "Running";
  return {
    id: `rl-${run.id}`,
    label: run.name,
    status: live ? "running" : "completed",
    startedAt: run.startedAt,
    finishedAt: live ? null : run.startedAt,
    parallelism: 4,
    surface: env?.surface || "chat",
  };
};

/** The whole run's log inputs: its latest attempts, one task each. */
export const logInputsOf = (run, env) => ({
  run: runInputOf(run, env),
  tasks: run.attempts.slice(-LOG_ATTEMPTS).map(taskOf),
});

/** One attempt's log inputs, so its drawer can show it whichever attempt it is. */
export const attemptLogInputsOf = (run, attempt, env) => ({
  run: runInputOf(run, env),
  tasks: [taskOf(attempt)],
});

/* ── test split and cost ─────────────────────────────────────────────────── */

/** Attempts per train task in a training run (the sample runs use this). */
export const ATTEMPTS_PER_TASK = 20;

/**
 * A finished run's test-split score: the exam, run as a normal run on the
 * test split. { passed, total, rate } — null while the run is still going
 * or the lock has no test split.
 */
export const testResultOf = (env, envState, run) => {
  const total = (envState?.lockedRelease?.splits?.test || []).length;
  if (!run || run.status !== "Done" || !total) return null;
  const rand = rngOf(`${env?.id}:${run.id}:test`);
  const rate = Math.max(
    0,
    Math.min(1, (run.passRate || 0) - 0.03 - rand() * 0.06),
  );
  const passed = Math.round(rate * total);
  return { passed, total, rate: passed / total };
};

/**
 * Each finished run's test score against the run before it (same way in
 * first): { run, result, prev, prevResult, delta, verdict }, newest first.
 * verdict: "better" | "worse" | "same" | "first" | "pending".
 */
export const testResultsOf = (env, envState, runs) =>
  runs.map((run) => {
    const result = testResultOf(env, envState, run);
    const done = runs.filter((r) => r.status === "Done");
    /* Only a version of the same thing is a fair comparison. */
    const prev =
      done.find(
        (r) =>
          r.way === run.way &&
          Date.parse(r.startedAt) < Date.parse(run.startedAt),
      ) || null;
    const prevResult = testResultOf(env, envState, prev);
    const delta =
      result && prevResult ? deltaPts(result.rate, prevResult.rate) : null;
    const verdict = !result
      ? "pending"
      : !prevResult
        ? "first"
        : delta > 0
          ? "better"
          : delta < 0
            ? "worse"
            : "same";
    return { run, result, prev, prevResult, delta, verdict };
  });

/** What a training run of the train split costs before it starts. */
export const costEstimateOf = (envState, perTask = ATTEMPTS_PER_TASK) => {
  const tasks = trainIdsOf(envState).length;
  const each = RL_SCALE.creditsPerSession;
  return { tasks, perTask, each, credits: tasks * perTask * each };
};
