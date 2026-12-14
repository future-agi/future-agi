import { HttpResponse, delay, passthrough } from "msw";

/*
 * localStorage.rlStub picks what every RL handler does, without a reload:
 * - unset or "off": pass every RL request through to the backend
 * - "full": answer with the full fixture
 * - "loading" | "empty" | "error" | "long": that state everywhere
 * - JSON {"default": "full", "<handler>": "<mode>"}: a mode per handler
 * Handlers: access, versions, lockPreview, lock, unlock, keyCreate (stand-ins); support,
 * runs, run, scenarios, passRules, attempts, runLogs, attempt, attemptLog, compare,
 * locks, workspaceRuns (the real rl-ui routes, in their real shapes).
 * Handler-only modes: access "noKey" (locked, no trainer key); keyCreate "saml" (the
 * SAML-scoped 403); lockPreview and lock "ready" (a ready-made environment's refusal);
 * support "unknown" (unserved list not known yet) and "heldOutOff" (held-out switched
 * off); scenarios, attempts and runLogs "many" (more than one page); compare "worse" (the newer
 * run's held-out score 15 pts lower, verdict worse); runs "one" (untagged attempts and
 * one named run).
 * Lock state: any access mode but "empty" starts locked with two earlier locks, and
 * versions/ (real, plus the stand-in's locked_versions while the backend has none),
 * locks/ and each run's lock show the same locks from first load, so the Overview card
 * reads Locked and Unlock works. Not locked, support/ says so and the Training runs tab
 * reads no runs (it lists the active lock's, runs/?lock=<id>).
 * Recipes:
 * - not locked: {"access":"empty"}
 * - locked, no trainer key yet (the RL training drawer offers Create key, Training runs doesn't listen): {"access":"noKey"}
 * - lock refused, too few test scenarios: {"access":"empty","lockPreview":"empty"}
 * - ready-made refusal: {"access":"empty","lockPreview":"ready","lock":"ready"}
 * - real versions/ untouched: {"versions":"off"}
 * - an attempt with no replay yet, and no log kept: {"attempt":"empty","attemptLog":"empty"}
 * - nothing scored in the compared runs: {"compare":"empty"}
 * - one named run, so nothing to compare yet: {"runs":"one"}
 * - which scenarios the outside agent can't play isn't known yet: {"support":"unknown"}
 * - a run with more attempts than one page: {"attempts":"many"}
 * - a run with more logs than one page: {"runLogs":"many"}
 * - a run with more scenarios than one page: {"scenarios":"many"}
 * - held-out switched off (the RL training drawer step 5 shows why): {"support":"heldOutOff"}
 * - mixed compare (400 compare_mixed): no recipe, open ?tab=rl-training&rlCompare= with
 *   rebook-ppo-3 (a model) and rebook-ppo-4 (an agent):
 *   tr_2a4c6e80-1b3d-4f5a-8c7e-000000000003,tr_2a4c6e80-1b3d-4f5a-8c7e-000000000004
 * Attempts 4 and 6 kept no log (4 also predates #9036: no has_log, the old replay shape).
 */
const MODES = new Set([
  "full",
  "off",
  "loading",
  "empty",
  "error",
  "long",
  "saml",
  "ready",
  "unknown",
  "many",
  "heldOutOff",
  "noKey",
  "worse",
  "one",
]);

const known = (mode) => (MODES.has(mode) ? mode : "full");

export const rlMode = (name) => {
  const raw = globalThis.localStorage?.getItem("rlStub");
  if (!raw) return "off";
  try {
    const parsed = JSON.parse(raw);
    if (typeof parsed === "string") return known(parsed);
    return known(parsed?.[name] ?? parsed?.default);
  } catch {
    return known(raw);
  }
};

const STUB_DELAY_MS = 800;

// makeBody(mode) gets full | empty | long | saml and returns a body or a Response.
export const answer = async (name, makeBody) => {
  const mode = rlMode(name);
  if (mode === "off") return passthrough();
  await delay(mode === "loading" ? "infinite" : STUB_DELAY_MS);
  if (mode === "error") {
    return HttpResponse.json(
      { error: "stub_failure", message: "Stubbed failure.", retryable: true },
      { status: 500 },
    );
  }
  const body = await makeBody(mode);
  return body instanceof Response ? body : HttpResponse.json(body);
};

// A null fixture (no trainer key) is an answer too, so only a missing mode falls back.
export const pick = (fixture, mode) =>
  mode in fixture ? fixture[mode] : fixture.full;

/*
 * What a click changes, per environment, so rl-access (its lock and trainer_key),
 * lock-preview, the lock routes, locks/ and runs/ agree without a reload. Seeded from the
 * mode, and again when the mode changes.
 */
export const rlState = {
  envs: new Map(),
  keys: [],
  keyNames: new Set(),
};

export const envState = (envId) => {
  if (!rlState.envs.has(envId)) {
    rlState.envs.set(envId, { seededFrom: null, lock: null, earlier: [] });
  }
  return rlState.envs.get(envId);
};
