/*
  Training runs on a locked environment (RL access tab).

  A trainer connects to the endpoint and runs attempts on the train split.
  Each attempt is one scenario played once: it ends Complete, at the Step
  limit, Cancelled or with a Grading error. The reward is 1 if the scenario
  passed, 0 if it failed, and none at all when it was not graded — never 0.
  Everything here is deterministic: the same environment, the same locked
  release and the same time always give the same runs. Runs start after the
  lock and after the first key exists; the Running one finishes after
  RL_RUN_HOURS.
*/
import { RL_SCALE, isBrowserRlEnv, splitOf } from "./release";
import { catalogueOfEnv } from "./catalogue";
import { browserFailureOf, browserReplayOf, rlAgentNameOf } from "./rlBrowser";
import { subGoalsOfScenario } from "./envModel";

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

/** What "Check key" says: it works on the train split, costs no credits.
    A revoked key, or no key at all, fails. */
export const keyCheckOf = (envState) => {
  const key = (envState?.rlKeys || [])[0] || null;
  if (!key) return { ok: false, reason: "none" };
  if (key.revokedAt) return { ok: false, reason: "revoked" };
  return { ok: true, split: "train", tasks: splitCount(envState, "train") };
};

const splitCount = (envState, which) =>
  envState?.lockedRelease?.splits?.[which]?.length || 0;

/* ── the commands a trainer runs ─────────────────────────────────────────── */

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

/** A run name nothing has used yet, for the way: the next checkpoint, or the next agent build. */
export const nextRunNameOf = (runs, way, agentName = "support-agent") => {
  const used = new Set((runs || []).map((r) => r.name));
  if (way === "model") {
    const n = (runs || [])
      .map((r) => Number((/^qwen-ckpt-(\d+)$/.exec(r.name) || [])[1]))
      .filter(Number.isFinite);
    return `qwen-ckpt-${(n.length ? Math.max(...n) : 9) + 1}`;
  }
  const pool = ["c3d9", "d84e", "e05a", "f6b1", "a9c7", "b1e2"];
  /* Builds of the same agent share its name. */
  const own = (runs || []).find((r) => r.way === "agent")?.name;
  const base = own ? own.split("@")[0] : agentName;
  const free = pool.find((h) => !used.has(`${base}@${h}`));
  return `${base}@${free || `x${used.size}`}`;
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

const SEC = 1000;

/** How long the live run goes on before it is Done. */
export const RL_RUN_HOURS = 2;
const RUN_MS = RL_RUN_HOURS * 3600 * 1000;

/* Five runs, oldest first, each starting `at` seconds after the first key
   (sample data: a trainer that was ready to go — runs appear within seconds):
   your agent, three model checkpoints, a newer build of your agent, and one
   checkpoint still training. */
const RUN_SPECS = [
  {
    key: "agent",
    name: "support-agent@a41f",
    way: "agent",
    base: 0.22,
    end: 0.43,
    at: 2,
    perScenario: 20,
  },
  {
    key: "ckpt-10",
    name: "qwen-ckpt-10",
    way: "model",
    base: 0.24,
    end: 0.4,
    at: 5,
    perScenario: 20,
    /* One task's grader kept failing in this run: most of its Not scored. */
    flaky: 0.8,
  },
  {
    key: "ckpt-11",
    name: "qwen-ckpt-11",
    way: "model",
    /* Sent model_address with its attempts: scored on test automatically. */
    address: "https://models.your-lab.com/qwen-ckpt-11/v1",
    base: 0.3,
    end: 0.5,
    at: 8,
    perScenario: 20,
  },
  {
    key: "agent-b72c",
    name: "support-agent@b72c",
    way: "agent",
    base: 0.3,
    end: 0.58,
    at: 11,
    perScenario: 20,
  },
  {
    key: "ckpt-12",
    name: "qwen-ckpt-12",
    way: "model",
    address: "https://models.your-lab.com/qwen-ckpt-12/v1",
    base: 0.4,
    end: 0.66,
    at: 14,
    perScenario: 20,
    live: true,
  },
];

const trainIdsOf = (envState) => envState?.lockedRelease?.splits?.train || [];

const titleOfScenario = (envState, id) =>
  (envState?.scenarios || []).find((s) => s.id === id)?.title || id;

/* What the simulated person says first: a request in their own words, from
   the environment's sample requests; never the scenario's title read aloud. */
const OPENINGS = [
  "Hi, I need some help with my booking.",
  "Hello, can you help me change something on my account?",
  "Hi there, I have a question about my last order.",
];
const openingOf = (env, rand) => {
  const asks = catalogueOfEnv(env)?.requests || [];
  const pool = asks.length ? asks : OPENINGS;
  return pool[Math.floor(rand() * pool.length)];
};

/** Passed over scored — an attempt with no reward is not in the count. */
export const passRateOf = (attempts) => {
  const scored = attempts.filter((a) => a.reward != null);
  if (!scored.length) return { passed: 0, scored: 0, rate: null };
  const passed = scored.filter((a) => a.reward === 1).length;
  return { passed, scored: scored.length, rate: passed / scored.length };
};

/* Trainers tag each attempt with a run name and a round number: the run name
   groups attempts into a training run, the round draws its curve. The sample
   runs have this many rounds. */
export const RL_ROUNDS = 8;

/** Pass rate by round: [{ round, rate }], rounds with a scored attempt only.
    An untagged attempt (no round) has no curve. */
export const roundsOf = (attempts) => {
  const by = new Map();
  attempts.forEach((a) => {
    if (a.round == null) return;
    if (!by.has(a.round)) by.set(a.round, []);
    by.get(a.round).push(a);
  });
  return [...by.keys()]
    .sort((x, y) => x - y)
    .map((round) => ({ round, rate: passRateOf(by.get(round)).rate }))
    .filter((r) => r.rate != null);
};

/* Runs start after the lock, and after a trainer key exists: nobody trains
   without one. No key, no anchor, no runs. */
const anchorOf = (envState) => {
  const lockedAt = Date.parse(envState?.lockedRelease?.at) || 0;
  /* A key revoked before this lock opens no runs on it. */
  const made = (envState?.rlKeys || [])
    .filter((k) => !k.revokedAt || Date.parse(k.revokedAt) > lockedAt)
    .map((k) => Date.parse(k.createdAt))
    .filter(Number.isFinite);
  if (!made.length) return null;
  return Math.max(lockedAt, Math.min(...made));
};

/* The live run is Running for RL_RUN_HOURS, then Done — unless an unlock or a
   revoked key stopped it first (Cancelled). */
/* When a run was stopped: by hand (rlStoppedRuns, Stop on Simulate › RL
   training) or by an unlock or a revoked key (rlCancelledAt), whichever came
   first after it started. 0 when it never was. */
const stopOf = (envState, spec, start) =>
  [
    Date.parse(envState?.rlStoppedRuns?.[spec.key]) || 0,
    Date.parse(envState?.rlCancelledAt) || 0,
  ]
    .filter((t) => t > start)
    .sort((a, b) => a - b)[0] || 0;

const statusOf = (envState, spec, start, now) => {
  if (!spec.live) return "Done";
  const ms = spec.ms || RUN_MS;
  const stopped = stopOf(envState, spec, start);
  if (stopped && stopped <= now && stopped - start < ms) return "Cancelled";
  return now - start < ms ? "Running" : "Done";
};

/* The pass rules (sub-goals) of each train scenario, once per build. */
const rulesByScenarioOf = (env, envState, ids) => {
  const rows = envState?.scenarios || [];
  return Object.fromEntries(
    ids.map((id) => {
      const row = rows.find((r) => r.id === id);
      const rules = row ? subGoalsOfScenario(row, env, envState) : [];
      return [id, rules.map((g) => ({ id: g.id, text: g.text, mark: g.mark }))];
    }),
  );
};

/* The rule a failed attempt did not meet: the one that names the tool the
   failure names, else a critical rule picked by the seed. */
const ruleForFailure = (rules, env, failure, rand) => {
  if (!rules.length) return null;
  const tool = toolsOf(env)
    .map(shortTool)
    .find((t) => String(failure).includes(t));
  const hit = tool ? rules.find((r) => r.text.includes(tool)) : null;
  if (hit) return hit;
  const critical = rules.filter((r) => r.mark === "critical");
  const pool = critical.length ? critical : rules;
  return pool[Math.floor(rand() * pool.length)];
};

const buildRun = (env, envState, spec, anchor, now, rulesOf) => {
  const start = anchor + spec.at * SEC;
  const status = statusOf(envState, spec, start, now);
  const train = trainIdsOf(envState);
  const run = `${env?.id}:${spec.key}`;
  const total = spec.count || train.length * spec.perScenario;
  const roundSize = Math.max(1, Math.ceil(total / RL_ROUNDS));
  const ms = spec.ms || RUN_MS;
  const stoppedAt = stopOf(envState, spec, start) || now;
  const done =
    status === "Done"
      ? 1
      : Math.min(
          0.96,
          Math.max(
            0.04,
            ((status === "Cancelled" ? stoppedAt : now) - start) / ms,
          ),
        );
  const count = Math.max(1, Math.round(total * done));
  const difficulty = Object.fromEntries(
    train.map((id) => [id, (rngOf(`${run}:d:${id}`)() - 0.5) * 0.5]),
  );
  const failedChecks = {};
  const attempts = [];
  for (let n = 1; n <= count; n += 1) {
    const scenarioId = train[(n - 1) % train.length];
    const rand = rngOf(`${run}:a:${n}`);
    const t = total > 1 ? (n - 1) / (total - 1) : 1;
    const p = Math.min(
      0.97,
      Math.max(
        0.03,
        spec.base + (spec.end - spec.base) * t + difficulty[scenarioId],
      ),
    );
    const u = rand();
    const flaky = spec.flaky && scenarioId === train[2 % train.length];
    let attemptStatus;
    let reward;
    if (flaky && u >= 0.035 && u < 0.06 + spec.flaky) {
      attemptStatus = "Grading error";
      reward = null;
    } else if (u < 0.035) {
      attemptStatus = "Cancelled";
      reward = null;
    } else if (u < 0.06) {
      attemptStatus = "Grading error";
      reward = null;
    } else if (rand() < p) {
      attemptStatus = "Complete";
      reward = 1;
    } else {
      attemptStatus = rand() < 0.35 ? "Step limit" : "Complete";
      reward = 0;
    }
    const failure =
      reward === 0
        ? isBrowserRlEnv(env)
          ? browserFailureOf(
              titleOfScenario(envState, scenarioId),
              rngOf(`${run}:f:${n}`),
            )
          : failureOf(env, rngOf(`${run}:f:${n}`))
        : null;
    const rule = failure
      ? ruleForFailure(
          rulesOf[scenarioId] || [],
          env,
          failure,
          rngOf(`${run}:g:${n}`),
        )
      : null;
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
      round: 1 + Math.floor((n - 1) / roundSize),
      status: attemptStatus,
      reward,
      failure,
      ruleId: rule?.id || null,
      failedRule: rule?.text || null,
      /* A cancelled attempt costs nothing; a grading error is charged (an
         open billing question). */
      credits: attemptStatus === "Cancelled" ? 0 : RL_SCALE.creditsPerSession,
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
  const rounds = roundsOf(attempts);
  return {
    id: spec.key,
    name: spec.name.replace("support-agent", rlAgentNameOf(env, envState)),
    way: spec.way,
    status,
    startedAt: new Date(start).toISOString(),
    /* When it finished: a live run after RL_RUN_HOURS, the rest at once. */
    endedAt:
      status === "Done"
        ? new Date(spec.live ? start + ms : start).toISOString()
        : null,
    /* The address the checkpoint answers on, if the trainer sent one. */
    address: spec.address || null,
    attempts,
    attemptCount: attempts.length,
    /* How many attempts the run is set to make: its progress while Running. */
    plannedAttempts: total,
    /* Started from Simulate › RL training (New training run), with its setup. */
    ...(spec.started && { started: spec.started }),
    passed,
    scored,
    passRate: rate,
    notScored: attempts.length - scored,
    credits: attempts.reduce((n, a) => n + a.credits, 0),
    rounds,
    series: rounds.map((r) => r.rate),
    perScenario,
  };
};

/* ── runs started from Simulate › RL training ────────────────────────────── */

/** How long a run started with New training run plays in the demo. */
export const STARTED_RUN_MS = 3 * 60 * 1000;

/**
 * A run started with New training run, as stored on the environment
 * (rlStartedRuns): { id, name, way, drive, perTask, address, startedAt,
 * fromRunId }. It plays like the live sample run, over STARTED_RUN_MS.
 */
export const startedRunPatch = (envState, setup, now = Date.now()) => {
  const list = envState?.rlStartedRuns || [];
  const id = `run-${now.toString(36)}`;
  return {
    rlStartedRuns: [
      ...list,
      {
        id,
        name: String(setup.name || "").trim(),
        way: setup.way,
        drive: setup.drive,
        perTask: setup.perTask,
        address: setup.address ? String(setup.address).trim() : null,
        startedAt: new Date(now).toISOString(),
        fromRunId: setup.fromRunId || null,
      },
    ],
  };
};

/* Stored runs that belong to the current lock and have started, as specs. */
const startedSpecsOf = (envState, now) => {
  const lockedAt = Date.parse(envState?.lockedRelease?.at) || 0;
  return (envState?.rlStartedRuns || [])
    .filter((r) => {
      const t = Date.parse(r.startedAt);
      return t >= lockedAt && t <= now;
    })
    .map((r) => {
      const rand = rngOf(`${r.id}:curve`);
      const base = 0.22 + rand() * 0.16;
      return {
        key: r.id,
        name: r.name,
        way: r.way,
        base,
        end: base + 0.16 + rand() * 0.14,
        at: 0,
        perScenario: r.perTask || ATTEMPTS_PER_TASK,
        address: r.address || null,
        live: true,
        ms: STARTED_RUN_MS,
        startedAt: r.startedAt,
        started: r,
      };
    });
};

/* The sample runs that have started on this lock: none without a key. */
const seededSpecsOf = (envState, now) => {
  const anchor = anchorOf(envState);
  if (anchor == null) return [];
  return RUN_SPECS.filter((s) => anchor + s.at * SEC <= now).map((s) => ({
    ...s,
    anchor,
  }));
};

/* Every run spec of this lock, less the ones deleted (rlHiddenRuns). */
const specsOf = (envState, now) => {
  const hidden = new Set(envState?.rlHiddenRuns || []);
  return [
    ...seededSpecsOf(envState, now),
    ...startedSpecsOf(envState, now).map((s) => ({
      ...s,
      anchor: Date.parse(s.startedAt),
    })),
  ].filter((s) => !hidden.has(s.key));
};

/** Stop a running run by hand: it ends Cancelled, attempts so far kept. */
export const stopRunPatch = (envState, runId, now = Date.now()) => ({
  rlStoppedRuns: {
    ...(envState?.rlStoppedRuns || {}),
    [runId]: new Date(now).toISOString(),
  },
});

/** Delete runs from the list (sample or started): they no longer show. */
export const hideRunsPatch = (envState, runIds) => ({
  rlHiddenRuns: [...new Set([...(envState?.rlHiddenRuns || []), ...runIds])],
});

/** Training runs on the locked train split, newest first. None until the
    environment is locked; the sample runs need a key too. A run shows once
    it has started. */
export const rlRunsOf = (env, envState, now = Date.now()) => {
  if (!envState?.lockedRelease || !trainIdsOf(envState).length) return [];
  const specs = specsOf(envState, now);
  if (!specs.length) return [];
  const rulesOf = rulesByScenarioOf(env, envState, trainIdsOf(envState));
  return specs
    .map((s) => buildRun(env, envState, s, s.anchor, now, rulesOf))
    .sort((a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt));
};

/** How many attempts the sample data sends with no run name. */
export const UNTAGGED_ATTEMPTS = 60;

/**
 * Attempts a trainer sent with no run name: a row of their own, never a
 * training run. No round, so no curve, and nothing to compare. Null until
 * the first run has started.
 */
export const untaggedRunOf = (env, envState, now = Date.now()) => {
  if (!envState?.lockedRelease || !trainIdsOf(envState).length) return null;
  const anchor = anchorOf(envState);
  if (anchor == null || anchor + SEC > now) return null;
  const spec = {
    key: "untagged",
    name: "Untagged attempts",
    way: "agent",
    base: 0.26,
    end: 0.32,
    at: 1,
    count: UNTAGGED_ATTEMPTS,
  };
  const rulesOf = rulesByScenarioOf(env, envState, trainIdsOf(envState));
  const run = buildRun(env, envState, spec, anchor, now, rulesOf);
  return {
    ...run,
    name: spec.name,
    way: null,
    untagged: true,
    status: "Done",
    attempts: run.attempts.map((a) => ({ ...a, round: null })),
    rounds: [],
    series: [],
  };
};

/** The earlier run of the same way in, or null: a score from another way
    in is not a fair comparison. */
export const previousRunOf = (runs, run) => {
  if (!run) return null;
  return (
    runs
      .filter(
        (r) =>
          r.way === run.way &&
          Date.parse(r.startedAt) < Date.parse(run.startedAt),
      )
      .sort((a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt))[0] ||
    null
  );
};

/** Runs this run can be compared with: the same way in, any other run. */
export const comparableRunsOf = (runs, run) =>
  runs.filter((r) => r.id !== run?.id && r.way === run?.way);

/** Percentage points between two pass rates, or null when either is missing. */
export const deltaPts = (a, b) =>
  a == null || b == null ? null : Math.round((a - b) * 100);

/** A change within this many points is "about the same": with ~20 attempts
    a scenario, one attempt moves the rate 5 points. */
export const SAME_WITHIN_PTS = 10;

/** The two runs in time order: [earlier, later]. */
export const inTimeOrder = (a, b) =>
  Date.parse(a.startedAt) <= Date.parse(b.startedAt) ? [a, b] : [b, a];

/** A scenario's variant ("rushed", "off-topic"…), which tells apart
    scenarios that share a title. */
export const variantOfScenarioId = (id) => {
  const m = String(id).match(/-\d+-([a-z-]+)$/);
  return m ? m[1].replace(/-/g, " ") : null;
};

/**
 * Two runs compared in time order, earlier → later, whatever order they were
 * picked in: overall change, how many scenarios got better / worse / stayed
 * about the same, and each scenario's rows, worst change first.
 */
export const compareRuns = (a, b) => {
  const [from, to] = inTimeOrder(a, b);
  const rows = to.perScenario
    .map((s) => {
      const o = from.perScenario.find((x) => x.id === s.id) || null;
      const rate = s.scored ? s.passed / s.scored : null;
      const was = o && o.scored ? o.passed / o.scored : null;
      const delta = deltaPts(rate, was);
      const change =
        delta == null
          ? "none"
          : delta >= SAME_WITHIN_PTS
            ? "better"
            : delta <= -SAME_WITHIN_PTS
              ? "worse"
              : "same";
      return {
        ...s,
        variant: variantOfScenarioId(s.id),
        before: o,
        rate,
        was,
        delta,
        change,
      };
    })
    .sort((x, y) => (x.delta ?? 999) - (y.delta ?? 999));
  const count = (c) => rows.filter((r) => r.change === c).length;
  return {
    from,
    to,
    rows,
    delta: deltaPts(to.passRate, from.passRate),
    better: count("better"),
    worse: count("worse"),
    same: count("same"),
  };
};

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

/* "Not met:" names the pass rule that failed, the same text the Pass rules
   tab shows. An attempt with no rule keeps its own failure text. */
const withRuleText = (replay, attempt) => {
  if (!attempt.failedRule || replay.failedCheck == null) return replay;
  return {
    ...replay,
    failedCheck: attempt.failedRule,
    steps: replay.steps.map((st) =>
      st.failedCheck ? { ...st, failedCheck: attempt.failedRule } : st,
    ),
  };
};

/**
 * One attempt's replay: what the simulated person said, each tool call with
 * its arguments and result, the model's replies, then the result.
 * { steps: [{ n, who, text, tool?, result?, failing? }], reward, failedCheck, version }
 */
export const replayOf = (env, run, attempt) => {
  /* A browser environment replays page or screen steps, not a chat. */
  if (isBrowserRlEnv(env))
    return withRuleText(browserReplayOf(env, run, attempt), attempt);
  const rand = rngOf(`${env?.id}:${run.id}:r:${attempt.id}`);
  const tools = toolsOf(env);
  const failed = attempt.reward === 0;
  const calls = 1 + Math.floor(rand() * Math.min(3, tools.length));
  const steps = [];
  const add = (s) => steps.push({ n: steps.length + 1, ...s });
  add({
    who: "customer",
    text: attempt.opening || openingOf(env, rand),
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
          ? "Before I go on, could you give me those details again?"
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
    failedCheck: failed ? attempt.failedRule || attempt.failure : null,
    reward: attempt.reward,
  });
  return {
    steps,
    reward: attempt.reward,
    failedCheck: failed ? attempt.failedRule || attempt.failure : null,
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

/* An attempt with no reward is "not scored" in the log, never "failed". */
const taskOf = (a) => ({
  id: a.id,
  title: `Attempt ${a.n} · ${a.title}`,
  status: a.reward === 1 ? "passed" : a.reward === 0 ? "failed" : "not scored",
  endLabel:
    a.reward == null
      ? `not scored · ${String(a.status).toLowerCase()}`
      : undefined,
  samples: [
    a.reward === 1 ? "passed" : a.reward === 0 ? "failed" : "not scored",
  ],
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

/* What a normal run of the test split would score for a finished run: a
   little below its train pass rate. Deterministic. */
const mockTestScore = (env, envState, run) => {
  const total = (envState?.lockedRelease?.splits?.test || []).length;
  const rand = rngOf(`${env?.id}:${run.id}:test`);
  const rate = Math.max(
    0,
    Math.min(1, (run.passRate || 0) - 0.03 - rand() * 0.06),
  );
  return { passed: Math.round(rate * total), total };
};

/** Only a finished run can be scored on the test split. An agent run is
    played by the trainer's agent; a model checkpoint through its address
    (see `testRunPatch`). */
export const canScoreOnTest = (run) =>
  !!run && !run.untagged && run.status === "Done" && !!run.way;

/** Scored on the test split by itself when it finishes, no button: an
    agent run (we know how to reach the agent) or a checkpoint whose trainer
    sent model_address with its attempts. */
export const autoScoresOnTest = (run) =>
  canScoreOnTest(run) && (run.way === "agent" || isHttpsAddress(run.address));

/* When a run's automatic test run ends (ms), or null. */
export const autoTestEndsOf = (run) =>
  autoScoresOnTest(run) && run.endedAt
    ? Date.parse(run.endedAt) + TEST_RUN_MS
    : null;

/** How long a test-split run takes in the sample data: long enough to see
    it running in its row, short enough to wait for. */
export const TEST_RUN_MS = 25000;

/** An address a model answers on: https, nothing else. */
export const isHttpsAddress = (text) => {
  try {
    const u = new URL(String(text || "").trim());
    return u.protocol === "https:" && u.hostname.includes(".");
  } catch {
    return false;
  }
};

/**
 * Start a test run for a finished run (the "Run test split" / "Score on
 * test" buttons). Its score lands when it ends (`endsAt`); until then the
 * row is Testing. An agent run plays itself. A model checkpoint is played
 * through `opts.address` (https, OpenAI chat format) with the same plain
 * agent loop, for this and the earlier checkpoint that has no score yet, so
 * the two are compared fairly. No address, no model run.
 */
export const testRunPatch = (
  env,
  envState,
  run,
  now = Date.now(),
  opts = {},
) => {
  if (!canScoreOnTest(run)) return null;
  const targets = [run];
  const address = String(opts.address || "").trim();
  if (run.way === "model") {
    if (!isHttpsAddress(address)) return null;
    const runs = rlRunsOf(env, envState, now);
    const prev = previousRunOf(runs, run);
    const scored = testRunsOf(env, envState, runs, now);
    if (prev && canScoreOnTest(prev) && !scored[prev.id]) targets.unshift(prev);
  }
  const fresh = targets.map((r) => {
    const { passed, total } = mockTestScore(env, envState, r);
    return {
      runId: r.id,
      at: new Date(now).toISOString(),
      endsAt: new Date(now + TEST_RUN_MS).toISOString(),
      passed,
      total,
      ...(run.way === "model" ? { way: "model", address } : {}),
    };
  });
  const ids = new Set(fresh.map((t) => t.runId));
  return {
    rlTestRuns: [
      ...fresh,
      ...(envState?.rlTestRuns || []).filter((t) => !ids.has(t.runId)),
    ],
  };
};

/** Test runs still going, by run id: { [runId]: endsAt (ms) }. */
export const testingOf = (envState, now = Date.now()) => {
  const out = {};
  (envState?.rlTestRuns || []).forEach((t) => {
    const ends = Date.parse(t.endsAt);
    if (ends > now) out[t.runId] = ends;
  });
  return out;
};

/**
 * The test runs there are, by run id: the automatic ones (agent runs, and
 * checkpoints that sent model_address) and what was started by hand since
 * the lock. { [runId]: { passed, total, rate, at } }
 */
export const testRunsOf = (env, envState, runs, now = Date.now()) => {
  const lockedAt = Date.parse(envState?.lockedRelease?.at) || 0;
  const testing = testingOf(envState, now);
  const out = {};
  /* Automatic: every run that scores itself, once its test run has ended. */
  runs.forEach((run) => {
    const ends = autoTestEndsOf(run);
    if (ends == null || ends > now) return;
    const { passed, total } = mockTestScore(env, envState, run);
    if (total)
      out[run.id] = {
        passed,
        total,
        rate: passed / total,
        at: new Date(ends).toISOString(),
      };
  });
  (envState?.rlTestRuns || []).forEach((t) => {
    if (
      Date.parse(t.at) >= lockedAt &&
      !testing[t.runId] &&
      runs.some((r) => r.id === t.runId) &&
      t.total
    )
      out[t.runId] = {
        passed: t.passed,
        total: t.total,
        rate: t.passed / t.total,
        at: t.at,
      };
  });
  return out;
};

/* ── before training: the starting score and "Do grades vary?" ──────────── */

/** The test split scored before any training, since the lock; null if not run. */
export const baselineOf = (envState) => {
  const b = envState?.rlBaseline;
  const lockedAt = Date.parse(envState?.lockedRelease?.at) || 0;
  if (!b || !b.total || Date.parse(b.at) < lockedAt) return null;
  return { ...b, rate: b.passed / b.total };
};

/** Score the test split now, before training: a starting point to beat.
    Deterministic from the environment; low, because nothing has trained yet. */
export const baselinePatch = (env, envState, now = Date.now()) => {
  const total = (envState?.lockedRelease?.splits?.test || []).length;
  if (!total) return null;
  const rate = 0.12 + rngOf(`${env?.id}:baseline`)() * 0.12;
  const passed = Math.round(rate * total);
  return {
    rlBaseline: {
      at: new Date(now).toISOString(),
      passed,
      total,
      rate: passed / total,
    },
  };
};

/** Tasks the "Do grades vary?" check plays, and tries each. */
export const VARY_TASKS = 3;
export const VARY_TRIES = 3;

/**
 * Three train tasks, three tries each: does a task pass sometimes and fail
 * sometimes? One that always passes or always fails gives a trainer nothing
 * to learn from. Deterministic from the environment id.
 * { tasks: [{ id, title, passes: [bool], state }], varies, total, constant }
 * state: "varies" | "always-fails" | "always-passes".
 */
export const varyCheckOf = (env, envState) => {
  const ids = [...splitOf(envState).train]
    .sort((a, b) => hashOf(`${env?.id}:v:${a}`) - hashOf(`${env?.id}:v:${b}`))
    .slice(0, VARY_TASKS);
  const tasks = ids.map((id) => {
    const rand = rngOf(`${env?.id}:vary:${id}`);
    const kind = rand();
    const passes =
      kind < 0.15
        ? Array(VARY_TRIES).fill(false)
        : kind < 0.25
          ? Array(VARY_TRIES).fill(true)
          : Array.from({ length: VARY_TRIES }, () => rand() < 0.5);
    /* A task that is not constant shows both outcomes. */
    if (kind >= 0.25 && passes.every((p) => p === passes[0]))
      passes[VARY_TRIES - 1] = !passes[0];
    const state = passes.every(Boolean)
      ? "always-passes"
      : passes.every((p) => !p)
        ? "always-fails"
        : "varies";
    return { id, title: titleOfScenario(envState, id), passes, state };
  });
  const varies = tasks.filter((t) => t.state === "varies").length;
  return {
    tasks,
    varies,
    total: tasks.length,
    constant: tasks.length - varies,
  };
};

/** What the check says, in short lines: { ok, line, warning }. */
export const varyTextOf = (check) => {
  const fails = check.tasks.filter((t) => t.state === "always-fails").length;
  const passes = check.tasks.filter((t) => t.state === "always-passes").length;
  const parts = [];
  if (fails)
    parts.push(
      fails === 1 ? "1 task always fails" : `${fails} tasks always fail`,
    );
  if (passes)
    parts.push(
      passes === 1 ? "1 task always passes" : `${passes} tasks always pass`,
    );
  const n = fails + passes;
  return {
    ok: n === 0,
    line: `Varies on ${check.varies} of ${check.total} tasks`,
    warning: n
      ? `${parts.join(", ")} — nothing to learn from ${n === 1 ? "it" : "them"}`
      : null,
  };
};

export const varyPatch = (now = Date.now()) => ({
  rlVary: { at: new Date(now).toISOString() },
});

/** Has the check been run since the lock? */
export const varyDoneOf = (envState) => {
  const v = envState?.rlVary;
  const lockedAt = Date.parse(envState?.lockedRelease?.at) || 0;
  return !!v && Date.parse(v.at) >= lockedAt;
};

/**
 * The smallest change in test score the split can tell apart: one test
 * scenario is 100/total points, and never less than 5 points.
 */
export const closeCallPts = (total) => Math.max(5, total > 0 ? 100 / total : 0);

/** Is this change smaller than the test split can tell apart? A change of
    nothing is "No change", not a close call. */
export const tooCloseToCall = (delta, total) =>
  delta != null &&
  delta !== 0 &&
  /* Deltas come from whole-number rates (44 − 33 = 11), so a gap of exactly
     one scenario (11.1 pts of 9) must not read as smaller than one. */
  Math.abs(delta) < closeCallPts(total) - 0.5;

/**
 * Each run's test-split score against the earlier run of the same way that
 * has one (else the starting point, once scored): { run, result, prev,
 * prevResult, delta, verdict, shortcut }, newest first.
 * verdict: "better" | "worse" | "same" | "close" (smaller than one test
 * scenario: too close to call) | "first" (scored) · "pending"
 * (finished, not scored yet; a model checkpoint is scored through its
 * address) · "testing" (a test run is going, until endsAt) · "training"
 * · "cancelled".
 * shortcut: practice rose against the previous run of the same way but the
 * test score did not.
 */
export const testResultsOf = (env, envState, runs, now = Date.now()) => {
  const tests = testRunsOf(env, envState, runs, now);
  const testing = testingOf(envState, now);
  /* A run that scores itself is Testing from when it finishes until its
     test run ends. */
  runs.forEach((run) => {
    const ends = autoTestEndsOf(run);
    if (ends != null && ends > now && !tests[run.id]) testing[run.id] = ends;
  });
  const base = baselineOf(envState);
  return runs.map((run) => {
    const result = tests[run.id] || null;
    const prevRun =
      runs
        .filter(
          (r) =>
            r.way === run.way &&
            tests[r.id] &&
            Date.parse(r.startedAt) < Date.parse(run.startedAt),
        )
        .sort((a, b) => Date.parse(b.startedAt) - Date.parse(a.startedAt))[0] ||
      null;
    const prev =
      prevRun || (base ? { name: STARTING_POINT, baseline: true } : null);
    const prevResult = prevRun ? tests[prevRun.id] : base;
    const delta =
      result && prevResult ? deltaPts(result.rate, prevResult.rate) : null;
    let verdict;
    if (run.status === "Running") verdict = "training";
    else if (run.status === "Cancelled") verdict = "cancelled";
    else if (testing[run.id]) verdict = "testing";
    else if (!result) verdict = "pending";
    else if (!prevResult) verdict = "first";
    else if (tooCloseToCall(delta, result.total)) verdict = "close";
    else verdict = delta > 0 ? "better" : delta < 0 ? "worse" : "same";
    const before = previousRunOf(runs, run);
    const shortcut =
      !!result &&
      delta != null &&
      delta <= 0 &&
      !!before &&
      deltaPts(run.passRate, before.passRate) > 0;
    return {
      run,
      result,
      prev: result ? prev : null,
      prevResult,
      delta,
      verdict,
      shortcut,
      endsAt: testing[run.id] || null,
    };
  });
};

/** What the first trained version is compared against. */
export const STARTING_POINT = "Starting point";

/** What a training run of the train split costs before it starts. */
/** Attempts per task the estimate uses: the user's number, or the default. */
export const attemptsPerTaskOf = (envState) =>
  envState?.rlAttemptsPerTask || ATTEMPTS_PER_TASK;

/** Set the attempts per task for the estimate (1–500). Null when not a whole number. */
export const attemptsPatch = (n) => {
  const v = Number(n);
  if (!Number.isInteger(v) || v < 1 || v > 500) return null;
  return { rlAttemptsPerTask: v };
};

/* Train tasks only: the test split is never served to the trainer, so it is
   never part of a training run's cost. */
export const costEstimateOf = (
  envState,
  perTask = attemptsPerTaskOf(envState),
) => {
  const tasks = trainIdsOf(envState).length;
  const each = RL_SCALE.creditsPerSession;
  return { tasks, perTask, each, credits: tasks * perTask * each };
};

/** How many training runs there are on the locked release, for the RL
    training tab's count. Cheap: never builds a run. */
export const rlRunCountOf = (envState, now = Date.now()) => {
  if (!envState?.lockedRelease || !trainIdsOf(envState).length) return 0;
  return specsOf(envState, now).length;
};

/** Training runs still going on a locked environment with a key, for the
    side menu's running count. Cheap: never builds attempts; the same rule as
    a run's Running status. */
export const rlRunningCountOf = (envState, now = Date.now()) => {
  if (!envState?.lockedRelease || !trainIdsOf(envState).length) return 0;
  return specsOf(envState, now).filter((s) => {
    const start = s.anchor + s.at * SEC;
    return statusOf(envState, s, start, now) === "Running";
  }).length;
};

/* ── Try a task: one attempt before anything is spent on training ────────── */

/** Models we call for a try; no sample agent is made. */
export const STOCK_MODELS = [
  { id: "gpt-4.1-mini", name: "GPT-4.1 mini" },
  { id: "claude-haiku-4-5", name: "Claude Haiku 4.5" },
];

/** The tasks a try can play: train split only, never a test one. Before the
    lock, the tasks the seeded split puts in train. */
export const tryableOf = (envState) => {
  const train = new Set(splitOf(envState).train);
  return (envState?.scenarios || []).filter(
    (s) => !s.archived && train.has(s.id),
  );
};

/** Who can play: the environment's agent (when it has one), a stock model,
    or the address of the trainer's own model. */
export const triersOf = (env, envState) => [
  ...(envState?.agent
    ? [
        {
          kind: "agent",
          label: `This environment's agent: ${rlAgentNameOf(env, envState)}`,
        },
      ]
    : []),
  ...STOCK_MODELS.map((m) => ({
    kind: "stock",
    model: m.id,
    label: `A stock model: ${m.name}`,
  })),
  { kind: "address", label: "My model's address" },
];

/** "This environment's agent: …" / "GPT-4.1 mini" / the address, for a stored try. */
export const whoTextOf = (env, envState, who) =>
  who?.kind === "agent"
    ? rlAgentNameOf(env, envState)
    : who?.kind === "stock"
      ? STOCK_MODELS.find((m) => m.id === who.model)?.name || who.model
      : who?.address || "Your model";

/** What a try costs, in one short line. Your own model server's cost is yours. */
export const tryCostOf = (who) =>
  `≈ ${RL_SCALE.creditsPerSession} credits${
    who?.kind === "address" ? " · your model server's cost is yours" : ""
  }`;

const TRY_PASS = { agent: 0.62, stock: 0.45, address: 0.4 };

/**
 * Play one attempt of a train task. Deterministic: the same environment,
 * task and player always give the same result. Null for a test task or a
 * model address that is not https. Returns the patch to store the try.
 * rlTries: [{ id, scenarioId, who, at, reward }], newest first.
 */
/** How long a try plays in the demo before its grade shows. */
export const TRY_MS = 8000;

/** True while a try is still playing. */
export const tryRunningOf = (t, now = Date.now()) =>
  !!t?.doneAt && Date.parse(t.doneAt) > now;

export const tryPatch = (env, envState, scenarioId, who, now = Date.now()) => {
  if (!tryableOf(envState).some((s) => s.id === scenarioId)) return null;
  if (who?.kind === "address" && !isHttpsAddress(who.address)) return null;
  const clean =
    who.kind === "address"
      ? { kind: "address", address: who.address.trim() }
      : who.kind === "stock"
        ? { kind: "stock", model: who.model }
        : { kind: "agent" };
  const tries = envState?.rlTries || [];
  /* Each try is its own attempt: the same task can pass once and fail the next. */
  const key = `${env?.id}:try:${scenarioId}:${clean.kind}:${clean.model || clean.address || ""}:${tries.length}`;
  const reward = rngOf(key)() < TRY_PASS[clean.kind] ? 1 : 0;
  return {
    rlTries: [
      {
        id: `try-${tries.length + 1}`,
        scenarioId,
        who: clean,
        at: new Date(now).toISOString(),
        /* A try plays the task in a sandbox: it is Running until doneAt. */
        doneAt: new Date(now + TRY_MS).toISOString(),
        reward,
      },
      ...tries,
    ],
  };
};

/** The tries still on the locked-or-not split (a task moved to test drops out
    of the list: a try is never a test attempt). */
export const triesOf = (envState) => {
  const ok = new Set(tryableOf(envState).map((s) => s.id));
  return (envState?.rlTries || []).filter((t) => ok.has(t.scenarioId));
};

/** "2 tries · last: Passed"; null when there are none. */
export const triesSummaryOf = (envState) => {
  const list = triesOf(envState);
  if (!list.length) return null;
  const n = `${list.length} ${list.length === 1 ? "try" : "tries"}`;
  if (tryRunningOf(list[0])) return `${n} · one running`;
  return `${n} · last: ${list[0].reward === 1 ? "Passed" : "Failed"}`;
};

/** A stored try as a run and an attempt the attempt drawer can open. */
export const tryAttemptOf = (env, envState, t) => {
  const title = titleOfScenario(envState, t.scenarioId);
  const row = (envState?.scenarios || []).find((s) => s.id === t.scenarioId);
  const rules = row
    ? subGoalsOfScenario(row, env, envState).map((g) => ({
        id: g.id,
        text: g.text,
        mark: g.mark,
      }))
    : [];
  const failure =
    t.reward === 0
      ? isBrowserRlEnv(env)
        ? browserFailureOf(title, rngOf(`${t.id}:f:${t.scenarioId}`))
        : failureOf(env, rngOf(`${t.id}:f:${t.scenarioId}`))
      : null;
  const rule = failure
    ? ruleForFailure(rules, env, failure, rngOf(`${t.id}:g:${t.scenarioId}`))
    : null;
  const attempt = {
    id: t.id,
    n: 1,
    scenarioId: t.scenarioId,
    title,
    kind: "try",
    round: null,
    status: "Complete",
    reward: t.reward,
    failure,
    ruleId: rule?.id || null,
    failedRule: rule?.text || null,
    credits: RL_SCALE.creditsPerSession,
  };
  const run = {
    id: `try:${t.id}`,
    name: `Try · ${whoTextOf(env, envState, t.who)}`,
    way: "agent",
    status: "Done",
    startedAt: t.at,
    attempts: [attempt],
  };
  return { run, attempt };
};

/* ── pass rules: how each sub-goal fared in a run ────────────────────────── */

/**
 * One row per pass rule (sub-goal) of the scenarios in the run:
 * { id, text, mark, passed, checked, rate, prevRate, delta }, the lowest
 * pass rate first. A rule is checked on every scored attempt of a scenario
 * that has it, and failed on the attempts whose `ruleId` it is. `prev` is
 * the previous run of the same way in (or null).
 */
export const passRulesOf = (env, envState, run, prev = null) => {
  const ids = [...new Set(run.attempts.map((a) => a.scenarioId))];
  const byScenario = rulesByScenarioOf(env, envState, ids);
  const tally = (attempts) => {
    const out = new Map();
    attempts.forEach((a) => {
      if (a.reward == null) return;
      (byScenario[a.scenarioId] || []).forEach((r) => {
        const row = out.get(r.id) || { ...r, passed: 0, checked: 0 };
        row.checked += 1;
        if (!(a.reward === 0 && a.ruleId === r.id)) row.passed += 1;
        out.set(r.id, row);
      });
    });
    return out;
  };
  const now = tally(run.attempts);
  const before = prev ? tally(prev.attempts) : new Map();
  return [...now.values()]
    .map((r) => {
      const o = before.get(r.id);
      const rate = r.checked ? r.passed / r.checked : null;
      const prevRate = o && o.checked ? o.passed / o.checked : null;
      return { ...r, rate, prevRate, delta: deltaPts(rate, prevRate) };
    })
    .sort((a, b) => (a.rate ?? 2) - (b.rate ?? 2));
};

/**
 * Health check: one task causes most of a run's Not scored attempts (a
 * grader or scenario problem, not the model). Null when Not scored is spread
 * out or rare. { id, title, notScored, of }.
 */
export const notScoredHotspotOf = (run) => {
  const rows = run?.perScenario || [];
  if (rows.length < 4 || (run.notScored || 0) < 5) return null;
  const top = rows
    .map((r) => ({ ...r, ns: r.total - r.scored }))
    .sort((a, b) => b.ns - a.ns)[0];
  if (!top || top.ns < 5 || top.ns / run.notScored < 0.25) return null;
  return { id: top.id, title: top.title, notScored: top.ns, of: run.notScored };
};
