// The last test of each deployment. A test is a real run of the agent, so one
// that is still going must not be forgotten when its window is closed, when the
// page is left or when it is loaded again: it lives here, not in the form. The
// session storage of this tab keeps only which run it is and when it started,
// never a token, an input or an output. Signing out clears both (utils/zustand).

import { createJSONStorage, persist } from "zustand/middleware";

import { create } from "src/utils/zustand";

export const TEST = Object.freeze({
  /** The call is out and has no answer yet. */
  SENDING: "sending",
  /** The run goes on; `runId` names it. */
  RUNNING: "running",
  /** It may still be running, and this page cannot find out. */
  UNCERTAIN: "uncertain",
  /** `answer` says how it ended. */
  ENDED: "ended",
  /** Nothing was started; `error` says why. */
  REFUSED: "refused",
});

const OPEN = new Set([TEST.SENDING, TEST.RUNNING, TEST.UNCERTAIN]);

/** Whether the run may still be going: another test would be a second run. */
export const isOpen = (test) => OPEN.has(test?.phase);

export const TOKEN_CODES = ["access_token_needed", "access_token_refused"];

// A run's own states that are not an end.
const OPEN_STATUSES = new Set(["running", "queued", "waiting", "paused"]);
// The server got no word from the agent: that says nothing about the run.
const NO_WORD = new Set(["unreachable", "timeout"]);
// The server asks no agent that is held. It can again once the agent runs.
const HELD_WORDS = {
  deployment_stopped: "The agent is stopped.",
  deployment_suspended: "The agent is paused.",
  deployment_busy: "The agent is being changed.",
};
const RUN_ID = /^[A-Za-z0-9_.:-]{1,256}$/;

// The server's sentence about a run may end with "Ask again.", but the page asks
// by itself, and a person could take it as advice to run the test again.
const reasonOf = (answer) =>
  answer?.error?.message?.replace(/ Ask again\.$/, "") ?? null;
const running = (status, note = null, more = {}) => ({
  phase: TEST.RUNNING,
  ...(status ? { status } : {}),
  note,
  needsToken: false,
  held: false,
  ...more,
});
const uncertain = (reason = null) => ({
  phase: TEST.UNCERTAIN,
  reason,
  note: null,
});

/** What the answer to the call that started the test says. */
export function afterStart(answer) {
  const { status, runId, error } = answer ?? {};
  if (typeof status !== "string") return uncertain();
  const mayGoOn = OPEN_STATUSES.has(status) || NO_WORD.has(status);
  if (mayGoOn && RUN_ID.test(runId ?? ""))
    return {
      ...running(status, NO_WORD.has(status) ? reasonOf(answer) : null),
      runId,
    };
  if (OPEN_STATUSES.has(status)) return uncertain(reasonOf(answer));
  // An agent that did not wake was never asked. One that got the call and gave
  // no answer, or broke off before it, may be working on it.
  if (NO_WORD.has(status) && error?.code !== "agent_not_awake")
    return uncertain(reasonOf(answer));
  return { phase: TEST.ENDED, answer };
}

/**
 * What a failed call to start says. A refusal (4xx) comes before anything
 * runs. Any other failure after the call went out only says that no answer
 * arrived: the gateway gives up before a long run ends, and the run goes on.
 */
export function afterStartError(error, sent) {
  const refused = !sent || (error?.status >= 400 && error?.status < 500);
  return refused
    ? {
        phase: TEST.REFUSED,
        error: { code: error?.code ?? null, message: error?.message ?? null },
      }
    : uncertain();
}

/** What the answer to "how is run `runId`?" says. */
export function afterQuestion(answer, runId) {
  const { status } = answer ?? {};
  // The status is kept: the last one, "running", is not known any more.
  if (typeof status !== "string" || NO_WORD.has(status))
    return running(status, reasonOf(answer));
  if (answer.runId !== runId) return uncertain(reasonOf(answer));
  // The agent refused the question, which is not how the run ended.
  if (status === "refused") return uncertain(reasonOf(answer));
  return OPEN_STATUSES.has(status)
    ? running(status)
    : { phase: TEST.ENDED, answer, followed: true };
}

export const RUN_NOT_KNOWN = "not-known";

/** What a failed question says; most failures only mean: ask again later. */
export function afterQuestionError(error, runId) {
  if (TOKEN_CODES.includes(error?.code))
    return running(null, error.message, { needsToken: true });
  if (Object.hasOwn(HELD_WORDS, error?.code))
    return running(
      null,
      `${HELD_WORDS[error.code]} This page asks for the result again once it runs.`,
      { held: true },
    );
  if (error?.code === "run_not_found")
    return {
      phase: TEST.ENDED,
      followed: true,
      answer: {
        status: RUN_NOT_KNOWN,
        runId,
        output: null,
        error: {
          message:
            "The agent does not know this run any more. Its logs may say how it ended.",
        },
      },
    };
  if ([400, 401, 403, 404].includes(error?.status))
    return uncertain(error.message);
  return running(
    null,
    "The last question got no answer. This page asks again.",
  );
}

/** What a reload keeps. A call without an answer can no longer get one. */
const keptOf = ({ phase, runId, startedAt, status }) => ({
  phase: phase === TEST.SENDING ? TEST.UNCERTAIN : phase,
  runId,
  startedAt,
  status,
});

export const useTestRuns = create(
  persist(
    (set, get) => ({
      tests: {},

      /** Start a test; null while the last one may still be running. */
      begin: (key) => {
        if (isOpen(get().tests[key])) return null;
        const startedAt = Date.now();
        const test = { phase: TEST.SENDING, runId: null, startedAt };
        set({ tests: { ...get().tests, [key]: test } });
        return startedAt;
      },

      /** Changes that test only: an answer that comes too late is dropped. */
      change: (key, startedAt, patch) => {
        const test = get().tests[key];
        if (!isOpen(test) || test.startedAt !== startedAt) return;
        set({ tests: { ...get().tests, [key]: { ...test, ...patch } } });
      },

      forget: (key) => {
        const { [key]: _gone, ...tests } = get().tests;
        set({ tests });
      },
    }),
    {
      name: "omega-deployment-tests",
      storage: createJSONStorage(() => sessionStorage),
      partialize: ({ tests }) => ({
        tests: Object.fromEntries(
          Object.entries(tests)
            .filter(([, test]) => isOpen(test))
            .map(([key, test]) => [key, keptOf(test)]),
        ),
      }),
    },
  ),
);
