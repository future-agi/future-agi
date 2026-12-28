/* Locking an environment, and the training pages built on the lock. */
import { ago, DAY, digest, newId, nowIso, uid } from "../../ids";
import { on, reply } from "../../router";
import { ENVIRONMENTS, envById, versionOf } from "../world/environments";
import { membersOf } from "../world/members";
import { actorRef } from "../world/people";
import {
  LOCKS,
  activeLock,
  isTestKey,
  lock,
  trainingOf,
  unlock,
} from "../world/training";
import { has, withEnv } from "./shared";

const REWARD = "futureagi.reward.v1";
const rate = (part, whole) =>
  whole ? Math.round((part / whole) * 10000) / 10000 : null;
const pageOf = (list, query, size = 50) => {
  const page = Number(query.page) || 1;
  const pageSize = Number(query.page_size) || size;
  return {
    count: list.length,
    page,
    page_size: pageSize,
    results: list.slice((page - 1) * pageSize, page * pageSize),
  };
};
const withLockedEnv = (handler) => withEnv(handler, "environment_id");

const split = (env, suite) => {
  const all = membersOf(env, suite);
  const test = all.filter(isTestKey).length;
  return { train: all.length - test, test };
};
const lockRef = (one) =>
  one && {
    id: one.id,
    label: one.label,
    locked_at: one.at,
    unlocked_at: one.unlockedAt,
  };
const lockedVersion = (env, one) => ({
  id: one.id,
  environment_version_id: versionOf(env, "environment", one.env).id,
  environment_label: `v${one.env}`,
  suite_version_id: versionOf(env, "suite", one.suite).id,
  suite_label: `v${one.suite}`,
  locked_at: one.at,
  locked_by: actorRef(one.by) ?? actorRef("Demo user"),
  unlocked_at: one.unlockedAt,
  unlocked_by: one.unlockedAt ? actorRef("Demo user") : null,
  ...split(env, one.suite),
  ready_release: null,
  comparable_with_ready: null,
  label: one.label,
});
export const lockedVersionsOf = (env) =>
  (LOCKS[env.id] ?? []).map((one) => lockedVersion(env, one));

const preview = (env) => {
  const suite = versionOf(env, "suite");
  const parts = split(env, suite?.n);
  const small = parts.test < 2;
  return {
    environment_version_id: versionOf(env, "environment")?.id ?? null,
    suite_version_id: suite?.id ?? null,
    proved: true,
    can_lock: !small,
    refusal: small
      ? { code: "too_few_scenarios", message: "Add more scenarios to lock." }
      : null,
    ...parts,
    test_target: parts.test,
    ready_release: null,
    comparable_with_ready: null,
  };
};

const board = withEnv((env) => ({
  locked_version: activeLock(env)?.label ?? null,
  tasks: membersOf(env, versionOf(env, "suite")?.n).map((one) => ({
    scenario_id: one.id,
    key: one.key,
    name: one.name,
    category: one.useCase,
    split: isTestKey(one) ? "test" : "train",
    source: "planned",
  })),
  preview: preview(env),
}));

const staleOf = (env, one) =>
  Boolean(one) &&
  (versionOf(env, "environment").n !== one.env ||
    versionOf(env, "suite").n !== one.suite);

const access = withLockedEnv((env) => {
  const now = activeLock(env);
  const parts = now && split(env, now.suite);
  const voice = env.type === "voice";
  return {
    environment_id: env.id,
    locked: Boolean(now),
    lock: now && {
      id: now.id,
      label: now.label,
      locked_at: now.at,
      stale: staleOf(env, now),
      changed_at: staleOf(env, now) ? env.updatedAt : null,
      train_tasks: parts.train,
      test_tasks: parts.test,
      servable_train_tasks: parts.train,
      unserved_count: 0,
      served_to_trainers: true,
      env_name: `maple-lane/${env.key}`,
      model_env_name: null,
      base_url: "https://api.example.com",
      reward_version: REWARD,
    },
    surface: null,
    trainer_key: keys.get(env.id) ?? null,
    rl_available: Boolean(now) && !voice,
    reason: voice
      ? "Voice environments can't be trained on yet."
      : now
        ? null
        : "Lock this environment to train on it.",
    unavailable_reason: voice ? "voice" : now ? null : "not_locked",
    sessions: [],
  };
});
const keys = new Map();

const summaryOf = (attempts) => {
  const passed = attempts.filter((one) => one.result === "passed").length;
  const scored = attempts.filter((one) => one.result !== "not_scored").length;
  return {
    attempts: attempts.length,
    scored,
    passed,
    not_scored: attempts.length - scored,
    pass_rate: rate(passed, scored),
  };
};
const creditsOf = (attempts) => (attempts.length * 0.12).toFixed(4);
const roundsOf = (run) =>
  Array.from({ length: run.rounds }, (_, i) => {
    const mine = run.attempts.filter((one) => one.round === i + 1);
    const { not_scored: _none, ...rest } = summaryOf(mine);
    return {
      round: i + 1,
      date: mine[0]?.openedAt ?? null,
      ...rest,
      checkpoint: mine[0]?.checkpoint ?? null,
    };
  });

const interval = (passed, n) => {
  const p = passed / n;
  const half = 1.96 * Math.sqrt((p * (1 - p)) / n);
  return [p - half, p + half].map(
    (v) => Math.round(Math.max(0, Math.min(1, v)) * 100) / 100,
  );
};
const heldOutOf = (run) =>
  run.heldOut && {
    evaluation_id: uid(`${run.id}:held-out`),
    lock: run.lockId,
    checkpoint: run.attempts.at(-1).checkpoint,
    state: "finished",
    pass_rate: rate(run.heldOut.passed, run.heldOut.graded),
    ci95: interval(run.heldOut.passed, run.heldOut.graded),
    coverage_too_low: false,
  };

const runRow = (env, run) => {
  const { pass_rate: trainingRate, ...counts } = summaryOf(run.attempts);
  const before = trainingOf(env).find(
    (one) => one.trains === run.trains && one.n < run.n,
  );
  return {
    run_ref: run.ref,
    kind: "labelled",
    trains: run.trains,
    name: run.name,
    state: run.state,
    lock: lockRef(LOCKS[env.id].find((one) => one.id === run.lockId)),
    rounds: run.rounds,
    last_checkpoint: run.attempts.at(-1).checkpoint,
    ...counts,
    training_pass_rate: trainingRate,
    trend: roundsOf(run).map((one) => one.pass_rate),
    credits: creditsOf(run.attempts),
    credits_partial: false,
    held_out: heldOutOf(run),
    reward_versions: [REWARD],
    compare_with: before
      ? {
          run_ref: before.ref,
          name: before.name,
          basis: "previous",
          lock_id: run.lockId,
        }
      : null,
    started_at: run.startedAt,
    ended_at: run.endedAt,
  };
};

const listRuns = withLockedEnv((env, { query }) => {
  const runs = trainingOf(env).filter(
    (run) => !query.lock || run.lockId === query.lock,
  );
  return {
    ...pageOf(
      runs.map((run) => runRow(env, run)),
      query,
    ),
    named_count: runs.length,
    environment_name: env.name,
  };
});

const listWorkspace = ({ query }) => {
  const envs = ENVIRONMENTS.filter(
    (env) => env.status === "completed" && env.type === "chat",
  );
  const rows = envs
    .flatMap((env) => {
      const base = {
        environment_id: env.id,
        environment_name: env.name,
        active_lock: lockRef(activeLock(env)),
      };
      const runs = trainingOf(env);
      return runs.length
        ? runs.map((run) => ({ ...base, run: runRow(env, run) }))
        : [{ ...base, run: null }];
    })
    .filter(
      (row) =>
        (!query.environment_id ||
          row.environment_id === query.environment_id) &&
        (!query.status || row.run?.state === query.status) &&
        (!query.trains || row.run?.trains === query.trains) &&
        (has(row.environment_name, query.search) ||
          has(row.run?.name, query.search)),
    );
  return {
    ...pageOf(rows, query),
    environments: envs.map((env) => ({
      environment_id: env.id,
      suite_release_id: null,
      name: env.name,
    })),
  };
};

const withTraining = (handler) =>
  withLockedEnv((env, request) => {
    const run = trainingOf(env).find(
      (one) => one.ref === request.params.run_ref,
    );
    return run
      ? handler(env, run, request)
      : reply(404, { detail: "This training run was not found." });
  });

const runDetail = withTraining((env, run) => {
  const row = runRow(env, run);
  const heldOut = heldOutOf(run);
  return {
    run_ref: run.ref,
    kind: row.kind,
    trains: run.trains,
    name: run.name,
    state: run.state,
    lock: row.lock,
    tiles: {
      training_pass_rate: row.training_pass_rate,
      attempts: row.attempts,
      not_scored: row.not_scored,
      credits: row.credits,
      credits_partial: false,
    },
    by_round: roundsOf(run),
    held_out: heldOut ? [heldOut] : [],
  };
});

const attemptsIn = (env, query) =>
  trainingOf(env)
    .filter((run) => !query.run || run.ref === query.run)
    .flatMap((run) => run.attempts)
    .filter(
      (one) =>
        (!query.scenario || one.scenario.key === query.scenario) &&
        (!query.result || one.result === query.result) &&
        (!query.round || String(one.round) === String(query.round)),
    );

const RULE = (scenario) => ({
  rule: scenario.subGoals.at(-1).name,
  what: scenario.subGoals.at(-1).what,
  kind: "code",
});

const attemptRow = (one) => ({
  attempt_ref: one.ref,
  kind: one.run.trains === "agent" ? "hosted_agent" : "outside_agent",
  number: one.number,
  round: one.round,
  checkpoint: one.checkpoint,
  scenario: one.scenario.key,
  title: one.scenario.name,
  result: one.result,
  reward: { passed: 1, failed: 0 }[one.result] ?? null,
  status: "complete",
  not_scored_reason: one.result === "not_scored" ? "grading_error" : null,
  steps: one.steps,
  credits: "0.1200",
  opened_at: one.openedAt,
  finished_at: one.finishedAt,
});

const listAttempts = withLockedEnv((env, { query }) =>
  pageOf([...attemptsIn(env, query)].reverse().map(attemptRow), query),
);

const scenarios = withLockedEnv((env, { query }) => {
  const byKey = Map.groupBy(attemptsIn(env, query), (one) => one.scenario.key);
  const rows = [...byKey.entries()].map(([key, list]) => {
    const [{ scenario }] = list;
    const missed = list.filter((one) => one.result === "failed").length;
    return {
      scenario: key,
      title: scenario.name,
      category: scenario.useCase,
      ...summaryOf(list),
      last_20: list
        .slice(-20)
        .reverse()
        .map((one) => ({ passed: 1, failed: 0 })[one.result] ?? null),
      most_common_failure: missed
        ? { ...RULE(scenario), missed, sentence: scenario.failure }
        : null,
    };
  });
  return pageOf(rows, query, 200);
});

const passRules = withLockedEnv((env, { query }) => {
  const byRule = Map.groupBy(
    attemptsIn(env, query).filter((one) => one.result !== "not_scored"),
    (one) => RULE(one.scenario).rule,
  );
  return {
    results: [...byRule.values()].map((list) => {
      const passed = list.filter((one) => one.result === "passed").length;
      const bad = list.find((one) => one.result === "failed");
      return {
        ...RULE(list[0].scenario),
        scenarios: new Set(list.map((one) => one.scenario.key)).size,
        checked: list.length,
        passed,
        pass_rate: rate(passed, list.length),
        common_sentence: bad?.scenario.failure ?? null,
      };
    }),
  };
});

const withAttempt = (handler) =>
  withLockedEnv((env, { params }) => {
    const one = attemptsIn(env, {}).find((a) => a.ref === params.attempt_ref);
    return one ? handler(one) : reply(404, { detail: "Attempt not found." });
  });

const attemptDetail = withAttempt((one) => {
  const { scenario } = one;
  const row = attemptRow(one);
  const scored = one.result !== "not_scored";
  return {
    attempt_ref: one.ref,
    kind: row.kind,
    scenario: scenario.key,
    title: scenario.name,
    result: one.result,
    reward: row.reward,
    reward_version: REWARD,
    credits: row.credits,
    round: one.round,
    checkpoint: one.checkpoint,
    run_ref: one.run.ref,
    rules: scored
      ? scenario.subGoals.map((goal, i) => {
          const held =
            one.result === "passed" || i < scenario.subGoals.length - 1;
          return {
            rule: goal.name,
            what: goal.what,
            kind: "code",
            held,
            sentence: held ? null : scenario.failure,
          };
        })
      : [],
    replay: [
      { role: "customer", text: scenario.opening },
      ...scenario.tools.slice(0, 2).map((tool) => ({
        role: "agent",
        tool,
        arguments: { order_number: "48213" },
        ok: true,
        output: { state: "ok" },
      })),
      {
        role: "agent",
        text: one.result === "failed" ? scenario.failure : scenario.outcome,
      },
    ],
    not_scored_reason: row.not_scored_reason,
    has_log: true,
  };
});

const attemptLog = withAttempt((one) => ({
  lines: [
    { at: one.openedAt, level: "info", text: `Started ${one.scenario.key}` },
    ...one.scenario.tools.map((tool) => ({
      at: one.openedAt,
      level: "info",
      text: `${tool} called`,
    })),
    one.result === "not_scored"
      ? { at: one.finishedAt, level: "error", text: "Grader timed out" }
      : { at: one.finishedAt, level: "info", text: `Graded: ${one.result}` },
  ],
  truncated: false,
}));

const runLogs = withTraining((_env, run, { query }) =>
  pageOf(
    [...run.attempts].reverse().map((one) => ({
      attempt_ref: one.ref,
      scenario: one.scenario.key,
      result: one.result,
      errors: one.result === "not_scored" ? 1 : 0,
      finished_at: one.finishedAt,
    })),
    query,
  ),
);

const verdict = (delta) =>
  delta == null
    ? null
    : Math.abs(delta) < 0.05
      ? "not enough to tell"
      : delta > 0
        ? "improved"
        : "worse";

const compare = withLockedEnv((env, { query }) => {
  const refs = [query.runs ?? query.run ?? []]
    .flat()
    .flatMap((one) => String(one).split(","));
  const runs = refs
    .map((ref) => trainingOf(env).find((run) => run.ref === ref))
    .filter(Boolean);
  if (runs.length < 2) return reply(400, { detail: "Pick two runs." });
  const totals = runs.map((run) => summaryOf(run.attempts).pass_rate);
  const held = runs.map((run) => heldOutOf(run));
  const both = held[0] && held.at(-1);
  const minus = (a, b) => Math.round((a - b) * 10000) / 10000;
  const delta = both ? minus(held.at(-1).pass_rate, held[0].pass_rate) : null;
  const trained = minus(totals.at(-1), totals[0]);
  const keys = [
    ...new Set(
      runs.flatMap((run) => run.attempts.map((one) => one.scenario.key)),
    ),
  ].sort();
  const rows = keys.map((key) => {
    const mine = runs.map((run) =>
      run.attempts.filter((one) => one.scenario.key === key),
    );
    return {
      scenario: key,
      title: env.scenarios.find((one) => one.key === key).name,
      by_run: runs.map((run, i) => {
        const { pass_rate: passRate, scored } = summaryOf(mine[i]);
        return { run_ref: run.ref, pass_rate: passRate, scored };
      }),
    };
  });
  const counts = { better: 0, worse: 0, same: 0, too_few: 0 };
  rows.forEach(({ by_run: cells }) => {
    const [a, b] = [cells[0], cells.at(-1)];
    if (Math.min(a.scored, b.scored) < 2) counts.too_few += 1;
    else if (a.pass_rate === b.pass_rate) counts.same += 1;
    else counts[b.pass_rate > a.pass_rate ? "better" : "worse"] += 1;
  });
  return {
    runs: runs.map((run, i) => ({
      run_ref: run.ref,
      name: run.name,
      held_out: held[i] && {
        checkpoint: held[i].checkpoint,
        pass_rate: held[i].pass_rate,
        ci95: held[i].ci95,
      },
      training_pass_rate: totals[i],
      reward_versions: [REWARD],
    })),
    reward_versions_differ: false,
    headline: {
      basis: "held_out",
      baseline: runs[0].ref,
      delta,
      verdict: verdict(delta),
      verdict_reason: both ? null : "no_held_out",
      training: {
        delta: trained,
        verdict: verdict(trained),
        verdict_reason: Math.abs(trained) < 0.05 ? "change_too_small" : null,
      },
    },
    counts,
    scenarios: rows,
  };
});

const heldOutList = withLockedEnv((env, { query }) =>
  pageOf(
    trainingOf(env)
      .filter((run) => run.heldOut && (!query.run || run.ref === query.run))
      .map((run) => ({
        ...heldOutOf(run),
        trains: run.trains,
        run_ref: run.ref,
        auto_started: true,
        total: run.heldOut.graded,
        graded: run.heldOut.graded,
        running: 0,
        waiting: 0,
        ungraded: 0,
        eta_seconds: null,
        started_at: run.endedAt,
        ended_at: run.endedAt,
      })),
    query,
  ),
);
const startHeldOut = withLockedEnv((env, { body }) => {
  const run = trainingOf(env).find((one) => one.ref === body.run_ref);
  if (run && !run.heldOut) {
    const passed = Math.round(30 * (run.to - 0.1));
    run.heldOut = { passed, graded: 30 };
  }
  return reply(201, {
    evaluation_id: run ? uid(`${run.id}:held-out`) : newId("held-out"),
  });
});

const support = withLockedEnv((env) => {
  const now = activeLock(env);
  const voice = env.type === "voice";
  const off = {
    supported: false,
    reason_code: voice ? "voice" : "not_served",
    reason: voice
      ? "Voice environments can't be trained on yet."
      : "Lock this environment to train on it.",
  };
  const on_ = { supported: true, reason_code: null, reason: null };
  const parts = now && split(env, now.suite);
  return {
    locked: Boolean(now),
    lock: now && {
      label: now.label,
      train_tasks: parts.train,
      test_tasks: parts.test,
    },
    outside_agent: {
      ...(now && !voice ? on_ : off),
      unserved_scenarios: { known: Boolean(now), count: 0, items: [] },
    },
    hosted_agent: now && !voice ? on_ : off,
    held_out: { available: Boolean(now), reason_code: null, reason: null },
  };
});

const mintKey = ({ body }) => {
  const key = {
    id: newId("key"),
    name: body.key_name ?? body.name ?? "Training key",
    api_key: `demo-key-${digest(nowIso()).slice(0, 12)}`,
    scope: "environment",
    created_at: nowIso(),
    expires_at: ago(-90 * DAY),
  };
  const env = envById(body.environment_id ?? body.environment);
  if (env) keys.set(env.id, key);
  return {
    status: true,
    result: { ...key, key_name: key.name, secret_key: "demo-secret" },
  };
};

const RL = "/simulate/api/rl-ui/{environment_id}";
const ENV = "/simulate/api/harness-environments/{id}/versions";
export const trainingRoutes = [
  on("get /simulate/api/rl-access/{environment_id}/", access),
  on("post /accounts/key/generate_secret_key/", mintKey),
  on("get /simulate/api/rl-ui/workspace/runs/", listWorkspace),
  on(`get ${RL}/runs/`, listRuns),
  on(`get ${RL}/runs/{run_ref}/`, runDetail),
  on(`get ${RL}/runs/{run_ref}/logs/`, runLogs),
  on(`get ${RL}/attempts/`, listAttempts),
  on(`get ${RL}/attempts/{attempt_ref}/`, attemptDetail),
  on(`get ${RL}/attempts/{attempt_ref}/log/`, attemptLog),
  on(`get ${RL}/compare/`, compare),
  on(`get ${RL}/held-out/`, heldOutList),
  on(`post ${RL}/held-out/`, startHeldOut),
  on(
    `get ${RL}/locks/`,
    withLockedEnv((env) => ({
      results: (LOCKS[env.id] ?? []).map((one) => ({
        ...lockRef(one),
        stale: staleOf(env, one),
        changed_at: null,
      })),
    })),
  ),
  on(`get ${RL}/scenarios/`, scenarios),
  on(`get ${RL}/pass-rules/`, passRules),
  on(`get ${RL}/support/`, support),
  on(`get ${ENV}/lock-preview/`, withEnv(preview)),
  on(`get ${ENV}/lock-split/`, board),
];
/** Lock and unlock answer with the version lists, so versions.js adds them. */
export const lockActions = { lock, unlock };
