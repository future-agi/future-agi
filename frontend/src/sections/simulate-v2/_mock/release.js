/*
  Environment releases (clarified plan, catalogue.md and rl.md).

  Release checks gate Ready: it starts, it resets, the reference solution
  passes, a wrong answer fails and hidden checks don't leak. They're recorded
  against the environment version they ran on; a later version is Checks
  pending until they run again. A ready release can be locked: tasks,
  train/test splits and the scorer freeze. Only a locked release has RL
  access — a split, an API key and attempts metered in credits.
*/
import { currentEnvVersion } from "./versions";
import { BENCH_TEST_ONLY, benchGraderOf } from "./rlBenchmark";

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

/* Agent types whose environments are voice (the world's agent type decides). */
const VOICE_AGENT_TYPES = ["voice_platform"];

/**
 * RL training is for every environment except voice: the backend
 * (rl_sessions.require_chat_environment) refuses only a voice environment, so
 * multi-agent, MCP, browser and computer-use environments all get it. An
 * environment says its surface; a catalogue world says its type ("voice"),
 * the agent type it is built for, or its template's surface.
 */
export const isBrowserRlEnv = (env) => {
  if (!env) return false;
  const surface = env.surface || env.template?.surface;
  if (surface) return surface === "browser";
  return env.agentType === "browser_agent";
};

export const isRlEnv = (env) => {
  if (!env) return false;
  /* A test-only public benchmark scores agents, never trains them. */
  if (benchGraderOf(env)?.testOnly) return false;
  const surface = env.surface || env.template?.surface;
  if (surface) return surface !== "voice";
  return !(
    env.type === "voice" ||
    /^voice$/i.test(String(env.typeLabel || "")) ||
    VOICE_AGENT_TYPES.includes(env.typeId) ||
    VOICE_AGENT_TYPES.includes(env.agentType)
  );
};

/**
 * Why a trainer can't run sessions on this environment, as dev's rl-access
 * says it; null when it can. Dev still lists these on RL training and keeps
 * the RL training row and drawer: the row names the reason once locked, and
 * Ways to train marks your agent outside Not supported. The Training runs
 * tab is left out for them.
 */
export const rlUnavailableReasonOf = (env) => {
  if (!env) return null;
  if (benchGraderOf(env)?.testOnly) return BENCH_TEST_ONLY;
  if (isRlEnv(env)) return null;
  return "RL sessions run chat environments only; this environment is a voice environment.";
};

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
        test.has(id)
          ? "test"
          : locked.splits.train.includes(id)
            ? "train"
            : null,
    };
  }
  return nextSplitOf(envState);
};

/* The split an earlier lock gave each scenario: the lock in force, else the
   latest one that was unlocked. Dev rule: each scenario keeps its split in
   every later lock. */
const earlierSplitOf = (envState) => {
  const from =
    envState?.lockedRelease?.splits || envState?.rlLockHistory?.[0]?.splits;
  return {
    train: new Set(from?.train || []),
    test: new Set(from?.test || []),
  };
};

/**
 * The split a lock made now would freeze: scenarios keep the split an earlier
 * lock gave them, new ones get the seeded default, and the author's moves
 * sit on top. Same shape as splitOf.
 */
export const nextSplitOf = (envState) => {
  const ids = (envState?.scenarios || [])
    .filter((s) => !s.archived)
    .map((s) => s.id);
  const moves = envState?.rlSplitMoves || {};
  const earlier = earlierSplitOf(envState);
  const seeded = (id) =>
    earlier.test.has(id)
      ? "test"
      : earlier.train.has(id)
        ? "train"
        : hash(id) % 5 === 0
          ? "test"
          : "train";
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

/** A lock needs both splits. */
export const canLockSplit = (envState) => {
  const { train, test } = nextSplitOf(envState);
  return train.length > 0 && test.length > 0;
};
export const LOCK_NEEDS_BOTH =
  "Needs at least one scenario in train and in test";

/** Move scenarios to train or test before locking. A locked split refuses (409 on the backend). */
export const moveSplitPatch = (envState, ids, split) => {
  if (envState?.lockedRelease) return null;
  const moves = { ...(envState?.rlSplitMoves || {}) };
  ids.forEach((id) => {
    moves[id] = split;
  });
  return { rlSplitMoves: moves };
};

/**
 * Lock: freeze this version and the split a lock would make now (each
 * scenario keeps the split an earlier lock gave it). Locking again over a
 * lock in force replaces it: the old one goes to the history and the attempts
 * running on it stop.
 */
export const lockPatch = (env, envState, now = Date.now()) => {
  const { train, test } = nextSplitOf(envState);
  const at = new Date(now).toISOString();
  const old = envState?.lockedRelease;
  return {
    lockedRelease: {
      version: versionOf(env, envState),
      at,
      splits: { train, test },
      rewardVersion: "reward r1",
    },
    ...(old && {
      rlLockHistory: [
        {
          version: old.version,
          at: old.at,
          unlockedAt: at,
          splits: old.splits,
        },
        ...(envState.rlLockHistory || []),
      ],
      rlCancelledAt: at,
    }),
  };
};

/**
 * Unlock (backend: unlocking cancels the lock's attempts as `unlocked`): the
 * lock goes to the history with its splits, running attempts stop, keys stay.
 * Scores stay with the runs; each scenario keeps its split for the next lock.
 */
export const unlockPatch = (envState, now = Date.now()) => {
  const old = envState?.lockedRelease;
  if (!old) return null;
  const at = new Date(now).toISOString();
  return {
    lockedRelease: null,
    rlLockHistory: [
      {
        version: old.version,
        at: old.at,
        unlockedAt: at,
        splits: old.splits,
      },
      ...(envState.rlLockHistory || []),
    ],
    rlCancelledAt: at,
  };
};

/** The reward version is fixed by the locked release; "reward r1" in older saves is v1. */
export const rewardLabelOf = (v) => String(v || "v1").replace(/^reward r/, "v");

/** Tool formats the tools listing can return (`?format=`; ORS is the default). */
export const TOOL_FORMATS = [
  { id: "ors", label: "ORS" },
  { id: "openai", label: "OpenAI tools" },
  { id: "anthropic", label: "Anthropic tools" },
  { id: "mcp", label: "MCP" },
];
export const isToolFormat = (id) => TOOL_FORMATS.some((f) => f.id === id);

/** Why an attempt is refused: "capacity" | "credits" (demo: ?rl=...). */
export const RL_REFUSALS = {
  capacity: {
    title: "No capacity right now — the attempt was refused, not queued.",
    todo: "Your trainer retries after the Retry-After time (30 s here).",
  },
  credits: {
    title: "Out of credits — the attempt was refused, not queued.",
    todo: "Raise your credit limit; it is not retried.",
  },
};

/** A new RL trainer key — only its masked form is ever kept. One key works on every RL environment in the workspace.
    `tail` = the last four characters of the key shown once at creation. */
export const rlKeyPatch = (
  envState,
  split = "train",
  tail = Math.random().toString(36).slice(2, 6),
) => {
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

/** Revoke a key (backend: a disabled key cancels its attempts as `key_revoked`). */
export const revokeKeyPatch = (envState, keyId, now = Date.now()) => {
  const at = new Date(now).toISOString();
  return {
    rlKeys: (envState?.rlKeys || []).map((k) =>
      k.id === keyId && !k.revokedAt ? { ...k, revokedAt: at } : k,
    ),
    rlCancelledAt: at,
  };
};

/** The key a trainer would use: the newest one. */
export const activeKeyOf = (envState) => (envState?.rlKeys || [])[0] || null;

/* ── at scale (T46; rl.md "What the environment must expose") ─────────────── */

/** Live attempts at once per organisation (RL_MAX_LIVE_SANDBOXES), and what an attempt costs. */
export const RL_SCALE = {
  limit: 20,
  creditsPerSession: 12,
  /* Per session: time to start, idle time, longest session, request size. */
  startMin: 15,
  idleMin: 15,
  maxHours: 4,
  requestMb: 2,
};

/** The isolation check (rl.md RL-2): sessions changing one record never share a world. */
export const RL_ISOLATION =
  "Two sessions changed the same record at once; each saw only its own world.";
