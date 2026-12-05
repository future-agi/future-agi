/*
  The only seam between the RL screens and RL data that dev can't answer yet.

  Every hook returns { data, isLoading, error, source }. `source` is "sample"
  until its route lands; each hook names the route and PR it will call, so
  wiring it is a change to this file only. No stage or component may import
  rlSampleData.ts: they come through here.

  What is live elsewhere and does not come through here: the environment, its
  scenarios, its versions and lock (useEnvironmentVersions, LockedVersionCard),
  the run plan's split membership after a lock (useRunPlan), and the runs list
  (useEnvironmentRuns).

  The preview viewer forces any refusal with setRlPreviewState(code).
*/
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

import {
  creditsPerAttempt,
  sampleAttempts,
  sampleEndpointExam,
  sampleRuns,
  sampleSplit,
  sampleTry,
  SAMPLE_BALANCE,
  SAMPLE_KEY,
  SAMPLE_LIVE_SANDBOXES,
  SAMPLE_STOCK_MODEL,
  type SampleEnv,
} from "./rlSampleData";
import type { RewardConfig } from "./rlReward";
import type { NotScoredCode, RlAttempt, RlRefusal, RlRun, RlSet } from "./rlTypes";

export type { SampleEnv as RlDataEnv };

export type RlSource = "live" | "sample";

export interface RlResult<T> {
  data: T;
  isLoading: boolean;
  error: RlRefusal | null;
  source: RlSource;
}

// ---------- the preview's forced state ----------

// A refusal code the preview forces on every hook that can meet it, or two
// whole-tab states: "environment_not_chat" (voice) and "viewer".
let previewCode: string | null = null;
const listeners = new Set<() => void>();
export function setRlPreviewState(code: string | null) {
  previewCode = code;
  listeners.forEach((l) => l());
}
const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => listeners.delete(l);
};
export function useRlPreviewState() {
  return useSyncExternalStore(subscribe, () => previewCode, () => previewCode);
}
const STATUS: Record<string, number> = {
  out_of_credits: 402,
  rl_session_limit: 429,
  session_starting: 503,
  sandbox_start_timed_out: 410,
  "401": 401,
};
const forced = (code: string | null, accepts: string[]): RlRefusal | null =>
  code && accepts.includes(code) ? { code, status: STATUS[code] } : null;

// ---------- what the sample "server" remembers, per environment ----------

interface SampleServerEnv {
  moves: Record<string, RlSet>;
  keyMade: boolean;
  keyChecked: boolean;
  firstAttempt: boolean;
  tries: RlAttempt[];
  rewards: RewardVersion[];
}
const EMPTY: SampleServerEnv = Object.freeze({ moves: {}, keyMade: false, keyChecked: false, firstAttempt: false, tries: [], rewards: [] });

// One saved reward: its version name, its settings, and when it was saved.
export interface RewardVersion {
  version: string;
  label: string;
  config: RewardConfig;
  savedAt: string;
}

interface SampleServer {
  byEnv: Record<string, SampleServerEnv>;
  patch: (envId: string, patch: Partial<SampleServerEnv>) => void;
}

export const useSampleServer = create<SampleServer>()(
  persist(
    (set) => ({
      byEnv: {},
      patch: (envId, patch) =>
        set((s) => ({ byEnv: { ...s.byEnv, [envId]: { ...EMPTY, ...s.byEnv[envId], ...patch } } })),
    }),
    { name: "rl-sample-server-v2", storage: createJSONStorage(() => sessionStorage) },
  ),
);
const useServerEnv = (envId: string) => useSampleServer((s) => s.byEnv[envId]) ?? EMPTY;

// ---------- step 4: the reward ----------

/*
  The environment's saved rewards. v1 is always Strict. Saving makes a new
  version and turns it on for new attempts; old attempts keep the version they
  were graded with (reward_version), so curves never mix two rewards.
  Real: a reward-definition route (planned; no PR yet). Code and rubrics run
  inside the private copy; the trainer never receives them.
*/
export function useRewardVersions(envId: string) {
  const { rewards } = useServerEnv(envId);
  const patch = useSampleServer((s) => s.patch);
  const save = useCallback(
    (config: RewardConfig, label: string) => {
      const version = `v${rewards.length + 2}`;
      patch(envId, { rewards: [{ version, label, config, savedAt: new Date().toISOString() }, ...rewards] });
      return version;
    },
    [envId, patch, rewards],
  );
  const reset = useCallback(() => patch(envId, { rewards: [] }), [envId, patch]);
  const active = rewards[0] ?? null;
  return { data: { rewards, active }, save, reset, isLoading: false, error: null as RlRefusal | null, source: "sample" as RlSource };
}

/*
  A few graded attempts to preview a reward on: one pass, fails with different
  rules, and one Not scored. Real: the environment's own recent attempts (PR 5556).
*/
export function useRewardPreview(env: SampleEnv, sets?: Record<string, RlSet>): RlResult<RlAttempt[]> {
  const data = useMemo(() => {
    const all = sampleAttempts(env, sets).filter((a) => !a.status);
    const pass = all.find((a) => a.reward === 1);
    const fails = all.filter((a) => a.reward === 0);
    const fail1 = fails[0];
    const fail2 = fails.find((a) => a !== fail1 && a.rules.filter((r) => r.result === "failed").length !== fail1?.rules.filter((r) => r.result === "failed").length) ?? fails[1];
    const none = all.find((a) => a.reward == null);
    return [pass, fail1, fail2, none].filter((a): a is RlAttempt => Boolean(a));
  }, [env, sets]);
  return { data, isLoading: false, error: null, source: "sample" };
}

// ---------- step 3: the split before a lock ----------

/*
  Each scenario's set before locking.
  Real: GET harness-environments/{id}/versions/lock-split/ (PR 5556).
  Sample: proposeSplit over the environment's real scenarios, plus the moves made here.
*/
export function useSplitPreview(env: SampleEnv): RlResult<{ sets: Record<string, RlSet>; moved: Record<string, RlSet> }> {
  const { moves } = useServerEnv(env.id);
  const proposed = useMemo(() => sampleSplit(env), [env]);
  const sets = useMemo(() => ({ ...proposed, ...moves }), [proposed, moves]);
  return { data: { sets, moved: moves }, isLoading: false, error: null, source: "sample" };
}

/*
  Move one scenario to practice or the exam before a lock.
  Real: POST harness-environments/{id}/versions/lock-split/choose/ {scenario_id, split}
  (PR 5556). Refusals: split_fixed, version_already_locked (409), 403.
*/
export function useChooseSplit(envId: string) {
  const patch = useSampleServer((s) => s.patch);
  const { moves } = useServerEnv(envId);
  const choose = useCallback(
    (key: string, set: RlSet) => patch(envId, { moves: { ...moves, [key]: set } }),
    [envId, moves, patch],
  );
  const reset = useCallback(() => patch(envId, { moves: {} }), [envId, patch]);
  return { choose, reset, isPending: false, error: null as RlRefusal | null, source: "sample" as RlSource };
}

// ---------- step 5: trainer key ----------

/*
  Make a trainer key for this environment (shown once).
  Real: POST the trainer-key route (PR 5156, 5556); keys listed on the Keys page as type "Trainer".
  Owner decision (plan v2, question 4, recommended default): anyone who can
  edit the environment makes a key; workspace admins and owners disable them.
*/
export function useTrainerKey(envId: string) {
  const { keyMade } = useServerEnv(envId);
  const patch = useSampleServer((s) => s.patch);
  return {
    data: keyMade ? SAMPLE_KEY : null,
    make: () => patch(envId, { keyMade: true }),
    isLoading: false,
    error: null as RlRefusal | null,
    source: "sample" as RlSource,
  };
}

/*
  Check a key reaches this environment. Free.
  Real: GET {RL}/check_key?env_name={id} (PR 5556). Refusals: 401,
  rl_trainer_route_refused, environment_mismatch, environment_not_found,
  environment_not_stageable, environment_unlocked, environment_not_chat.
*/
export function useCheckKey(envId: string, { locked }: { locked: boolean }) {
  const code = useRlPreviewState();
  const { keyChecked } = useServerEnv(envId);
  const patch = useSampleServer((s) => s.patch);
  const [error, setError] = useState<RlRefusal | null>(null);
  const check = () => {
    const refusal = forced(code, ["401"]) ?? (locked ? null : { code: "environment_unlocked", status: 410 });
    setError(refusal);
    patch(envId, { keyChecked: !refusal });
  };
  return { data: keyChecked && !error ? { ok: true } : null, check, isLoading: false, error, source: "sample" as RlSource };
}

// ---------- step 6: did a trainer connect? ----------

/*
  The first and newest attempts from a trainer on this environment.
  Real: polls GET harness-environments/rl-access/{environment_id}/ (PR 5556),
  newest 50 attempts and the newest failed call's refusal.
*/
export function useRlAccess(env: SampleEnv, sets?: Record<string, RlSet>) {
  const code = useRlPreviewState();
  const { firstAttempt } = useServerEnv(env.id);
  const patch = useSampleServer((s) => s.patch);
  const attempts = useMemo(() => sampleAttempts(env, sets), [env, sets]);
  const first = firstAttempt ? attempts[attempts.length - 1] : null;
  return {
    data: { first, newest: firstAttempt ? attempts.slice(0, 50) : [] },
    // The preview's "play a sample first attempt".
    playSample: () => patch(env.id, { firstAttempt: true }),
    isLoading: false,
    error: forced(code, ["out_of_credits", "rl_session_limit", "401", "sandbox_start_timed_out"]),
    source: "sample" as RlSource,
  };
}

// ---------- step 8: attempts and runs ----------

export interface AttemptFilters {
  grade?: "all" | "pass" | "fail" | "not_scored" | "no_grade";
  task?: string;
  rule?: string;
  reason?: NotScoredCode | "";
}

export const matchesFilters = (a: RlAttempt, f: AttemptFilters) => {
  if (f.grade === "pass" && a.reward !== 1) return false;
  if (f.grade === "fail" && a.reward !== 0) return false;
  if (f.grade === "not_scored" && !a.notScored) return false;
  if (f.grade === "no_grade" && !a.status) return false;
  if (f.task && a.taskKey !== f.task) return false;
  if (f.rule && !a.rules.some((r) => r.id === f.rule)) return false;
  if (f.reason && a.notScored !== f.reason) return false;
  return true;
};

/*
  Attempts on this environment: trainer attempts plus the tries from step 2.
  Real: GET {RL}/sessions?env_name={id} (PR 5556); newest 50 from rl-access.
*/
export function useAttempts(env: SampleEnv, sets?: Record<string, RlSet>, filters: AttemptFilters = {}): RlResult<RlAttempt[]> {
  const { tries, firstAttempt } = useServerEnv(env.id);
  // Trainer attempts exist only once a trainer connected (the preview plays one in step 6).
  const all = useMemo(() => [...tries, ...(firstAttempt ? sampleAttempts(env, sets) : [])], [tries, firstAttempt, env, sets]);
  const data = useMemo(() => all.filter((a) => matchesFilters(a, filters)), [all, filters]);
  return { data, isLoading: false, error: null, source: "sample" };
}

/*
  One attempt, opened.
  Real: alk.trainer.session_record / GET {RL}/sessions/{id} (PR 5556), later
  the real ChatCallDrawer fed by the attempt record.
*/
export function useAttempt(env: SampleEnv, id: string | null, sets?: Record<string, RlSet>): RlResult<RlAttempt | null> {
  const { data } = useAttempts(env, sets);
  return { data: data.find((a) => a.id === id) ?? null, isLoading: false, error: null, source: "sample" };
}

/*
  Training runs, by the run name a trainer sends.
  Real: needs the run name and round tag (planned, no PR) on top of PR 5556's attempts.
*/
export function useTrainingRuns(envId?: string): RlResult<RlRun[]> {
  const connected = useSampleServer((s) => (envId ? Boolean(s.byEnv[envId]?.firstAttempt) : false));
  const data = useMemo(() => (envId && connected ? sampleRuns({ id: envId }) : []), [envId, connected]);
  return { data, isLoading: false, error: null, source: "sample" };
}

// Every environment's sample training runs and session facts, for the RL training page.
export function useRlSessionFacts() {
  const byEnv = useSampleServer((s) => s.byEnv);
  return useMemo(
    () => ({
      factsFor: (envId: string) => {
        const e = byEnv[envId] ?? EMPTY;
        return { hasTry: e.tries.length > 0, keyMade: e.keyMade, firstAttempt: e.firstAttempt };
      },
      runsFor: (envId: string) => (byEnv[envId]?.firstAttempt ? sampleRuns({ id: envId }) : []),
    }),
    [byEnv],
  );
}

// ---------- step 2: a try with a stock model or the customer's model ----------

export type TryPlayer = "stock" | "my_model";
export type TryPhase = "idle" | "starting" | "playing" | "done" | "refused";

const LINE_MS = 450;

/*
  One try in place.
  Real, stock model: needs the RL web addresses plus a built-in player; no PR
  has the player. Owner decision (question 2 default): one named stock model,
  "About N credits", no free promise.
  Real, my model: POST {RL}/runs with one task and one repeat (PR 5155); it
  makes a normal run record in the Runs tab.
*/
export function useTryTask(env: SampleEnv) {
  const code = useRlPreviewState();
  const patch = useSampleServer((s) => s.patch);
  const { tries } = useServerEnv(env.id);
  const [phase, setPhase] = useState<TryPhase>("idle");
  const [attempt, setAttempt] = useState<RlAttempt | null>(null);
  const [shown, setShown] = useState(0);
  const [error, setError] = useState<RlRefusal | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);

  const run = (scenarioKey: string | null, player: TryPlayer, modelUrl?: string) => {
    clearTimeout(timer.current);
    setError(null);
    setShown(0);
    if (player === "my_model" && modelUrl && !/^https:\/\/(?!localhost|127\.|10\.|192\.168\.)\S+$/.test(modelUrl.trim())) {
      setPhase("refused");
      setError({ code: "policy_endpoint_private", status: 400 });
      return;
    }
    const refusal = forced(code, ["out_of_credits", "rl_session_limit", "sandbox_start_timed_out"]);
    if (refusal) {
      setPhase("refused");
      setError(refusal);
      return;
    }
    const result = sampleTry(env, scenarioKey, player);
    setAttempt(result);
    setPhase("starting");
    // A copy still starting is not an error: the preview can hold it there.
    if (code === "session_starting") return;
    const step = (n: number) => {
      timer.current = setTimeout(() => {
        setShown(n);
        if (n < result.transcript.length) {
          setPhase("playing");
          step(n + 1);
        } else {
          setPhase("done");
          patch(env.id, { tries: [result, ...tries.filter((t) => t.id !== result.id)] });
        }
      }, LINE_MS);
    };
    step(1);
  };
  const reset = () => {
    clearTimeout(timer.current);
    setPhase("idle");
    setAttempt(null);
    setError(null);
  };
  return {
    run,
    reset,
    phase,
    data: attempt,
    shown,
    error,
    isLoading: phase === "starting" || phase === "playing",
    source: "sample" as RlSource,
    stockModel: SAMPLE_STOCK_MODEL,
    triedCount: tries.length,
  };
}

// ---------- step 9: the exam on a model address (whole agent) ----------

/*
  Score a model address on the exam tasks with our reference agent loop.
  Real: no backend. Owner decision (question 1 default): we run a plain
  reference agent loop on our side with the customer's model address, for
  both the starting and the trained model, so the comparison is fair; it
  measures the model, not the customer's full agent.
*/
export function useEndpointExam(envId: string, examTasks: number) {
  const [data, setData] = useState<{ baseline: number; trained: number; tasks: number } | null>(null);
  const [isPending, setPending] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);
  const run = () => {
    setPending(true);
    timer.current = setTimeout(() => {
      setPending(false);
      setData({ ...sampleEndpointExam({ id: envId }), tasks: examTasks });
    }, 900);
  };
  return { run, data, isPending, error: null as RlRefusal | null, source: "sample" as RlSource };
}

// ---------- step 5: cost ----------

/*
  Credits per attempt and the balance.
  Real: a credit estimate route (planned, no PR). Credits per attempt comes
  from this environment's own finished runs when the runs list carries
  credits; the balance from the app's credit hook when the tab can reach it.
*/
export function useCostEstimate(envId: string): RlResult<{ creditsPerAttempt: number; balance: number; liveSandboxes: number }> {
  const data = useMemo(
    () => ({ creditsPerAttempt: creditsPerAttempt(envId), balance: SAMPLE_BALANCE, liveSandboxes: SAMPLE_LIVE_SANDBOXES }),
    [envId],
  );
  return { data, isLoading: false, error: null, source: "sample" };
}
