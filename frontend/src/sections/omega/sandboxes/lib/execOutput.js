import { isRefusedByBilling, sandboxErrorText } from "./offerCopy";
import { limitReached } from "./runningLimit";

/**
 * State of one streamed command in the Run tab, folded from the exec SSE
 * events (`started` {execId}, `stdout`/`stderr` {data}, `exit` {...},
 * `error` {message}) and stream failures. Pure, so it is unit-tested.
 */
export const EXEC_IDLE = Object.freeze({
  status: "idle",
  execId: null,
  chunks: [],
  outcome: null,
  error: null,
  // It goes on without this page.
  isKept: false,
  // Its connection is lost, and the page tries to come back to it: "lost", or
  // "full" while the person reads as many outputs as the server allows.
  isAway: false,
  // How a command whose output can't be read ("unread") ended after Cancel.
  stopped: null,
});

const MAX_CHUNKS = 5000;

/** Why the page stopped waiting for the end of a command. */
export const GAVE_UP = {
  silent:
    "The connection to the sandbox was lost without a word, so this page stopped waiting. The command may still run.",
  stop: "The sandbox did not say that this command has ended, so this page stopped waiting. The command may still run.",
  over: "The command does not run any more, but how it ended did not arrive here.",
};
/** How a kept command ended when it did not end by itself: [word, note]. */
const KEPT_ENDS = {
  lost: [
    "End not known",
    "The server restarted while this command ran, so how it ended is not known. It may still run in the sandbox: Hibernate stops it.",
  ],
  hibernate: ["Stopped", "It stopped because the sandbox went to sleep."],
  destroy: ["Stopped", "It stopped because the sandbox was deleted."],
};
/** The line under a command that says why it ended, or "". */
export const endNote = (outcome) => KEPT_ENDS[outcome?.reason]?.[1] ?? "";

/** The end of a command that is over may still be on its way. */
export const END_WAIT_MS = 3000;

/**
 * A command on its way to the sandbox. `waking`: the sandbox is hibernated, so
 * EE resumes it before the command starts; `runningLimit` (runningLimit.js, or
 * null) is for the words when that resume is refused.
 */
export function startExec(
  command,
  { waking = false, runningLimit = null } = {},
) {
  return { ...EXEC_IDLE, status: "starting", command, waking, runningLimit };
}

/** A command that the sandbox keeps, before its output is read. */
export const keptExec = ({ command, execId }) => ({
  ...startExec(command),
  status: "running",
  execId,
  isKept: true,
});

/** The page lost its connection to a command that goes on, or got none. */
export const awayExec = (state, failure) =>
  state.isKept && state.status === "running"
    ? { ...state, isAway: failure?.status === 429 ? "full" : "lost" }
    : state;

const UNREAD = {
  runs: "The output of this command can't be read now. The command may still run: Cancel stops it.",
  Cancelled: "This command was stopped. Its output can't be read now.",
  Ended: "This command does not run any more. Its output can't be read now.",
};
/** After Cancel for a command whose output can't be read. */
export const stoppedUnread = (state, stopped) =>
  state.status === "unread"
    ? { ...state, stopped, error: UNREAD[stopped] }
    : state;
/** It may still run, although the page does not follow it. */
export const mayStillRun = (state) =>
  state.status === "unread" && !state.stopped;

/**
 * The words for a start EE refused because of billing (402), and
 * for a resume it refused at the workspace's running cap (409 with
 * reason quota_exceeded), or null for any other refusal. EE's own words speak
 * of "this call" and say "destroy" where the page says "delete".
 */
function wakeRefusal(state, result) {
  if (isRefusedByBilling(result))
    return `The command didn't run. ${sandboxErrorText(result)}`;
  if (!state.waking) return null;
  if (result.reason !== "quota_exceeded" && result.code !== "quota_exceeded")
    return null;
  const then = "Hibernate or delete one, then run the command again.";
  const reached = state.runningLimit
    ? limitReached(state.runningLimit, then)
    : `This workspace is at its limit of running sandboxes. ${then}`;
  return `The sandbox couldn't resume, so the command didn't run. ${reached}`;
}

export function applyExecEvent(before, event) {
  const data = event?.json;
  const state = before.isAway ? { ...before, isAway: false } : before;
  switch (event?.event) {
    case "started":
      return {
        ...state,
        status: "running",
        execId: data?.execId ?? null,
        isKept: Boolean(data?.isKept),
      };
    case "stdout":
    case "stderr": {
      if (typeof data?.data !== "string" || data.data.length === 0)
        return state;
      const chunks = [
        ...state.chunks,
        { stream: event.event, text: data.data },
      ];
      return {
        ...state,
        chunks: chunks.length > MAX_CHUNKS ? chunks.slice(-MAX_CHUNKS) : chunks,
      };
    }
    case "exit":
      return { ...state, status: "done", outcome: data ?? {} };
    case "error":
      return {
        ...state,
        status: "failed",
        error: data?.message || "The command stream reported an error.",
      };
    default:
      return state;
  }
}

/** A stream that stopped without an `exit` event. */
export function applyExecEnd(state, result) {
  if (state.status === "done" || state.status === "failed") return state;
  if (result?.isUnread)
    return { ...state, status: "unread", isAway: false, error: UNREAD.runs };
  if (result && result.ok === false) {
    return {
      ...state,
      status: "failed",
      error:
        wakeRefusal(state, result) ||
        result.message ||
        "The command could not be started.",
    };
  }
  if (result?.closed) return { ...state, status: "closed" };
  return {
    ...state,
    status: "failed",
    error: "The command stream ended before the command finished.",
  };
}

/**
 * One-line summary for the output header. A failure's reason can be a long
 * sentence, so the header says only "Failed" and the reason is shown in full
 * under it (RunOutput).
 */
export function describeOutcome(state) {
  if (state.status === "starting")
    return state.waking ? "Resuming the sandbox…" : "Starting…";
  if (state.isAway && state.status === "running")
    return state.isAway === "full"
      ? "Too many outputs are open, trying again…"
      : "Connection lost, trying again…";
  if (state.status === "running") return "Running…";
  if (state.status === "closed") return "Stopped watching";
  if (state.status === "unread") return state.stopped ?? "Output can't be read";
  if (state.status === "failed") return "Failed";
  const outcome = state.outcome;
  if (!outcome) return "";
  if (KEPT_ENDS[outcome.reason]) return KEPT_ENDS[outcome.reason][0];
  if (outcome.cancelled) return "Cancelled";
  if (outcome.timedOut) return "Timed out";
  if (outcome.error) return outcome.error;
  const code =
    outcome.exitCode === null ? "no exit code" : `exit ${outcome.exitCode}`;
  return outcome.signal ? `${code} (${outcome.signal})` : code;
}

export function isExecLive(state) {
  return state.status === "starting" || state.status === "running";
}
