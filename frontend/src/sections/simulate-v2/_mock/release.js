/*
  Environment releases (clarified plan, catalogue.md and rl.md).

  Release checks gate Ready: it starts, it resets, the reference solution
  passes, a wrong answer fails and hidden checks don't leak. They're recorded
  against the environment version they ran on; a later version is Checks
  pending until they run again. A ready release can be locked: tasks,
  train/test splits and the scorer freeze. Only a locked release has RL
  access — a split, an API key and sessions metered in credits.
*/
import { currentEnvVersion } from "./versions";

export const RELEASE_CHECKS = [
  {
    id: "starts",
    label: "Starts",
    proves: "A fresh world starts with its seed data and tools.",
  },
  {
    id: "resets",
    label: "Resets",
    proves: "Two sessions in a row start from the same state.",
  },
  {
    id: "reference",
    label: "Reference passes",
    proves: "The reference solution passes every scenario.",
  },
  {
    id: "wrong",
    label: "Wrong answer fails",
    proves: "A deliberately wrong answer fails the checks.",
  },
  {
    id: "leaks",
    label: "No leaks",
    proves: "Hidden checks and reference answers never reach the agent.",
  },
];

const versionOf = (env, envState) =>
  currentEnvVersion(env, envState)?.label || "v1";

/** Where the checks stand on this version: { version, checkedVersion, stale, ready, results }. */
export const checksStateOf = (env, envState) => {
  const version = versionOf(env, envState);
  const rec = envState?.releaseChecks || null;
  const stale = !!rec && rec.version !== version;
  const results = Object.fromEntries(
    RELEASE_CHECKS.map((c) => [
      c.id,
      rec && !stale ? rec.results?.[c.id] || "pending" : "pending",
    ]),
  );
  return {
    version,
    checkedVersion: rec?.version || null,
    stale,
    ready: RELEASE_CHECKS.every((c) => results[c.id] === "passed"),
    results,
  };
};

/** The checks run on this version. A world with no scenarios can't prove its reference. */
export const runChecksPatch = (env, envState) => {
  const hasScenarios = (envState?.scenarios || []).some((s) => !s.archived);
  return {
    releaseChecks: {
      version: versionOf(env, envState),
      at: new Date().toISOString(),
      results: Object.fromEntries(
        RELEASE_CHECKS.map((c) => [
          c.id,
          c.id === "reference" && !hasScenarios ? "failed" : "passed",
        ]),
      ),
    },
  };
};

/* A small seeded hash, so the same scenarios always land in the same split. */
const hash = (s) => {
  let h = 0;
  for (let i = 0; i < s.length; i += 1)
    h = ((h << 5) - h + s.charCodeAt(i)) | 0;
  return Math.abs(h);
};

/* ── the split before locking (backend: versions/lock-split + choose) ──────── */

/** RL access is chat only: the backend refuses voice environments (environment_not_chat). */
export const isRlEnv = (env) => !["voice", "multi"].includes(env?.surface);

/**
 * Each scenario's split. Locked: the locked split, read-only. Not locked: a
 * seeded ~80/20 default, with the author's moves on top
 * (envState.rlSplitMoves = { [scenarioId]: "train" | "test" }).
 * Returns { train: ids, test: ids, moved: n, locked: bool, of(id) }.
 */
export const splitOf = (envState) => {
  const locked = envState?.lockedRelease;
  if (locked?.splits) {
    const test = new Set(locked.splits.test);
    return {
      train: locked.splits.train,
      test: locked.splits.test,
      moved: 0,
      locked: true,
      of: (id) =>
        test.has(id) ? "test" : locked.splits.train.includes(id) ? "train" : null,
    };
  }
  const ids = (envState?.scenarios || [])
    .filter((s) => !s.archived)
    .map((s) => s.id);
  const moves = envState?.rlSplitMoves || {};
  const seeded = (id) => (hash(id) % 5 === 0 ? "test" : "train");
  let test = ids.filter((id) => (moves[id] || seeded(id)) === "test");
  let train = ids.filter((id) => !test.includes(id));
  /* A lock needs at least one of each. */
  if (!test.length && train.length > 1) {
    test = [train.at(-1)];
    train = train.slice(0, -1);
  }
  const testSet = new Set(test);
  return {
    train,
    test,
    moved: Object.keys(moves).filter(
      (id) => ids.includes(id) && moves[id] !== seeded(id),
    ).length,
    locked: false,
    of: (id) => (testSet.has(id) ? "test" : ids.includes(id) ? "train" : null),
  };
};

/** Move scenarios to train or test before locking. A locked split refuses (409 on the backend). */
export const moveSplitPatch = (envState, ids, split) => {
  if (envState?.lockedRelease) return null;
  const moves = { ...(envState?.rlSplitMoves || {}) };
  ids.forEach((id) => {
    moves[id] = split;
  });
  return { rlSplitMoves: moves };
};

/** Lock: freeze this version and the split as it stands (the author's moves included). */
export const lockPatch = (env, envState) => {
  const { train, test } = splitOf(envState);
  const titleOf = (id) =>
    (envState.scenarios || []).find((s) => s.id === id)?.title || id;
  const now = Date.now();
  /* A trainer already tried it: what the sessions table looks like in use. */
  const rlSessions = [
    ...train.slice(0, 3).map((id, i) => ({
      id: `rl-${id}`,
      task: titleOf(id),
      split: "train",
      status: ["Complete", "Step limit", "Cancelled"][i],
      release: versionOf(env, envState),
      rewardVersion: "v1",
      reward: [1, 0, null][i],
      ...(i === 2 && { rewardNote: "Not scored" }),
      credits: 12 + i * 3,
    })),
    ...test.slice(0, 1).map((id) => ({
      id: `rl-${id}`,
      task: titleOf(id),
      split: "test",
      status: "Grading error",
      release: versionOf(env, envState),
      rewardVersion: "v1",
      reward: null,
      rewardNote: "Not scored",
      credits: 9,
    })),
  ];
  return {
    lockedRelease: {
      version: versionOf(env, envState),
      at: new Date(now).toISOString(),
      splits: { train, test },
      rewardVersion: "reward r1",
    },
    rlSessions: [
      ...rlSessions,
      {
        id: `rl-${train[0] || "x"}-live`,
        task: titleOf(train[0]),
        split: "train",
        status: "Running",
        release: versionOf(env, envState),
        rewardVersion: "v1",
        reward: null,
        rewardNote: "Not finished",
        credits: 4,
      },
    ],
  };
};

/* How a session finished (rl.md: complete, step limit or cancelled, each
   reported differently). Older saves said Finished / Failed. */
const SESSION_STATUS = { Finished: "Complete", Failed: "Step limit" };
export const sessionStatusOf = (s) => SESSION_STATUS[s?.status] || s?.status;

/** The reward version is fixed by the locked release; "reward r1" in older saves is v1. */
export const rewardLabelOf = (v) => String(v || "v1").replace(/^reward r/, "v");

/** Tool formats the session prompt can be returned in. */
export const TOOL_FORMATS = [
  { id: "openai", label: "OpenAI tools" },
  { id: "anthropic", label: "Anthropic tools" },
  { id: "mcp", label: "MCP" },
];
export const isToolFormat = (id) => TOOL_FORMATS.some((f) => f.id === id);

/** Why a session is refused: "capacity" | "credits" (demo: ?rl=...). */
export const RL_REFUSALS = {
  capacity: {
    title: "No capacity right now — the session was refused, not queued.",
    todo: "The SDK retries on its own after the Retry-After time (30 s here).",
  },
  credits: {
    title: "Out of credits — the session was refused, not queued.",
    todo: "Raise your credit limit; the SDK stops and reports it.",
  },
};

/** A trainer opens a session: it keeps the release and reward version it ran with. */
export const openSessionPatch = (envState, split, rewardVersion) => {
  const ids = (envState?.lockedRelease?.splits || {})[split] || [];
  const sessions = envState?.rlSessions || [];
  const id = ids[sessions.length % Math.max(1, ids.length)];
  const task =
    (envState?.scenarios || []).find((s) => s.id === id)?.title || id || "Task";
  return {
    rlSessions: [
      {
        id: `rl-${Date.now().toString(36)}`,
        task,
        split,
        status: "Complete",
        release: envState?.lockedRelease?.version || "v1",
        rewardVersion,
        reward: rewardVersion === "v2" ? 0.75 : 1,
        credits: 12,
      },
      ...sessions,
    ],
  };
};

/** A new API key for RL access — only its masked form is ever kept. */
export const rlKeyPatch = (envState, split) => {
  const tail = Math.random().toString(36).slice(2, 6);
  return {
    rlKeys: [
      {
        id: `rlk-${Date.now().toString(36)}`,
        masked: `fi_rl_••••••••${tail}`,
        split,
        createdAt: new Date().toISOString(),
      },
      ...(envState?.rlKeys || []),
    ],
  };
};

/** The trainer's calls, on the futureagi SDK: tasks, a session, a tool call with its reward. */
export const rlCodeOf = (env, envState, split, toolFormat = "openai") => {
  const r = envState?.lockedRelease;
  const tool = (env?.tools || [])[0]?.name || "lookup_order";
  return `from futureagi import Client

client = Client()  # FI_API_KEY: your RL access key
envr = client.rl.environment("${env?.id || "<environment-id>"}", release="${r?.version || "v1"}", split="${split}")
envr.tool_format = "${toolFormat}"

for task in envr.tasks():
    # the SDK retries refused sessions after Retry-After
    session = envr.open_session(task.id)      # a fresh, isolated world
    prompt = session.prompt()                 # instructions and tools
    result = session.call_tool("${tool}", {...})
    print(result.output, result.reward, result.finished)
    session.close()                           # final reward, reward ${envState?.rlReward || rewardLabelOf(r?.rewardVersion)}`;
};

/* ── at scale (T46; rl.md "What the environment must expose") ─────────────── */

/** Sessions one environment runs at once, and what a session costs. */
export const RL_SCALE = { limit: 200, creditsPerSession: 12 };

/** The isolation check (rl.md RL-2): many sessions, one record, no sharing. */
export const RL_ISOLATION =
  "200 sessions changed the same record at once; each saw only its own world.";

/** The clients a trainer can call the endpoint with. */
export const RL_CLIENTS = [
  { id: "sdk", label: "futureagi SDK" },
  { id: "ors", label: "Any ORS client" },
];

/** The same calls over the Open Reward Standard HTTP API, for existing ORS clients. */
export const orsCodeOf = (envId, release, split) =>
  `# Point any Open Reward Standard client at this base URL
BASE=https://api.futureagi.com/rl/ors/v1
KEY="Authorization: Bearer $FI_API_KEY"   # your RL access key

curl -H "$KEY" "$BASE/environments/${envId}/tasks?split=${split}&release=${release}"
curl -H "$KEY" -X POST "$BASE/environments/${envId}/sessions" -d '{"task_index": 0}'
curl -H "$KEY" -X POST "$BASE/sessions/<session-id>/tools/<tool>" -d '{...}'
#   → output, reward, finished`;

/** The full loop, many sessions at once: the guide's example (rl.md worked example). */
export const rlLoopCodeOf = (env, envState) => {
  const r = envState?.lockedRelease;
  return `import asyncio
from futureagi import AsyncClient

client = AsyncClient()  # FI_API_KEY: your RL access key
envr = client.rl.environment(
    "${env?.id || "<environment-id>"}", release="${r?.version || "v1"}", split="train"
)

async def episode(task):
    # its own copy of the world
    async with envr.open_session(task.id) as session:
        prompt = await session.prompt()
        while True:
            call = my_policy(prompt)  # your model
            result = await session.call_tool(call.name, call.args)
            if result.finished:
                return result.reward

tasks = await envr.tasks()
batch = tasks[:${RL_SCALE.limit}]
rewards = await asyncio.gather(*(episode(t) for t in batch))
train_step(rewards)  # your training code`;
};
