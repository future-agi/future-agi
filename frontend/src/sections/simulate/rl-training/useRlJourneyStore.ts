import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

import type { RlRoute, RlStageId } from "./rlTraining.constants";

/*
  Where a user is in the RL journey, per environment, for the browser session.
  It keeps only what no server holds yet: the open step, the way to connect the
  user chose, that the grading step was read, and the last try launched from
  step 2 (so the matching run can be found on return). Facts the server knows
  (a lock, a test-split run, a key, a first attempt) are passed to stageDone.
*/
export interface RlJourneyState {
  stage: RlStageId;
  route: RlRoute | null;
  routeConfirmed: boolean;
  gradingOpened: boolean;
  lastTry: { scenarioKey: string | null; at: string; player: string } | null;
}

export const INITIAL_JOURNEY: RlJourneyState = Object.freeze({
  stage: "agent",
  route: null,
  routeConfirmed: false,
  gradingOpened: false,
  lastTry: null,
});

interface Store {
  byEnv: Record<string, RlJourneyState>;
  update: (envId: string, patch: Partial<RlJourneyState>) => void;
  reset: (envId: string) => void;
}

export const useRlJourneyStore = create<Store>()(
  persist(
    (set) => ({
      byEnv: {},
      update: (envId, patch) =>
        set((s) => ({
          byEnv: { ...s.byEnv, [envId]: { ...INITIAL_JOURNEY, ...s.byEnv[envId], ...patch } },
        })),
      reset: (envId) =>
        set((s) => {
          const next = { ...s.byEnv };
          delete next[envId];
          return { byEnv: next };
        }),
    }),
    // v2: the nine-step journey; the v1 state is dropped.
    { name: "rl-journey-preview-v2", storage: createJSONStorage(() => sessionStorage) },
  ),
);

export function useRlJourney(envId: string) {
  const state = useRlJourneyStore((s) => s.byEnv[envId]) ?? INITIAL_JOURNEY;
  const update = useRlJourneyStore((s) => s.update);
  return { ...state, set: (patch: Partial<RlJourneyState>) => update(envId, patch) };
}

// The facts each step's "done" reads (plan v2, "A step is done when the thing is true").
export interface JourneyFacts {
  // A way to connect is chosen and allowed for this environment.
  routeAllowed: boolean;
  // At least one try from this tab has finished (a run for own-agent tries, the session store for sample tries).
  hasTry: boolean;
  // A locked version with no unlockedAt exists.
  locked: boolean;
  // A trainer key exists and its check passed.
  keyChecked: boolean;
  // The first attempt from a trainer arrived.
  firstAttempt: boolean;
  // An exam run on the test split has finished.
  hasExamRun: boolean;
}

export function stageDone(state: Pick<RlJourneyState, "routeConfirmed" | "gradingOpened">, facts: JourneyFacts) {
  return {
    agent: state.routeConfirmed && facts.routeAllowed,
    try: facts.hasTry,
    split: facts.locked,
    // Reading: a tick once opened.
    grading: state.gradingOpened,
    ready: facts.keyChecked,
    train: facts.firstAttempt,
    // Optional, never done.
    report: false,
    // Shows a count, never done.
    results: false,
    exam: facts.hasExamRun,
  } satisfies Record<RlStageId, boolean>;
}
