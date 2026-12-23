import { INCOMPLETE_RUN_MESSAGE } from "../api/sandboxesApi";
import { richResult, showsSomething } from "./richResult";
import { formatSeconds } from "./runOptions";
import { isRouteRefusedByGateway } from "./routeCapabilities";

/**
 * The cells of the Code runner, folded from what a run streams back. Pure, so
 * it is unit-tested. One cell is
 *
 * { id, language, code, limit (seconds or null), startedAt,
 *   status: "resuming" | "starting" | "running" | "done",
 *   execId,        // what Stop refers to, once the run has started
 *   kernel,        // ran in the sandbox's kept Python, so variables stay
 *   newSession,    // that Python was started for this cell
 *   lostVariables, // it was started again since the last cell that used it
 *   outputs,       // [{ kind: "stdout"|"stderr", text } |
 *                  //  { kind: "result", result: richResult(…) } |
 *                  //  { kind: "error", text }]
 *   executionCount, end }
 */
export const CELLS_KEPT = 50;

/** The template whose image has a Python that keeps its variables. */
export const PYTHON_TEMPLATE = "python-data";

export const CODE_FONT = {
  fontFamily: '"JetBrains Mono", "SFMono-Regular", Menlo, Consolas, monospace',
  fontSize: 11,
  lineHeight: 1.6,
};

/** What the panel starts with; `cells` has the newest first. */
export const CODE_START = Object.freeze({
  language: "python",
  code: 'import platform\nprint("python", platform.python_version())',
  // Seconds picked under "Stop after"; null follows the deployment's default.
  limit: null,
  cells: [],
  // Why this sandbox keeps no variables between Python cells, or null.
  fresh: null,
  // Why the last press of Run ran nothing, or null.
  problem: null,
  // Python was started anew by hand and no cell has run since.
  restarted: false,
});

const shellSingleQuote = (value) => `'${String(value).replace(/'/g, "'\\''")}'`;

/** The command that runs a cell in a process of its own. */
export function buildExecCommand(language, code) {
  if (language === "python") return `python3 -c ${shellSingleQuote(code)}`;
  if (language === "javascript") return `node -e ${shellSingleQuote(code)}`;
  // Run Bash cells under bash explicitly. Passing the raw snippet lets the
  // exec route fall back to /bin/sh when the image has no bash, which would
  // silently run a "Bash" cell under a different shell. With `bash -c` a
  // missing bash surfaces as the server's real non-zero exit (127).
  return `bash -c ${shellSingleQuote(code)}`;
}

export const isCellLive = (cell) => Boolean(cell) && cell.status !== "done";

export function newCell({ id, language, code, limit, startedAt, waking }) {
  return {
    id,
    language,
    code,
    limit,
    startedAt,
    status: waking ? "resuming" : "starting",
    execId: null,
    kernel: false,
    newSession: false,
    lostVariables: false,
    outputs: [],
    executionCount: null,
    end: null,
  };
}

function errorText(error) {
  if (!error) return "";
  if (typeof error === "string") return error;
  if (Array.isArray(error.traceback) && error.traceback.length > 0)
    return error.traceback.join("\n");
  return (
    [error.name, error.value].filter(Boolean).join(": ") || error.message || ""
  );
}

/** Text goes on where it stopped; a result or an error is a block of its own. */
function addText(outputs, kind, text) {
  if (typeof text !== "string" || text === "") return outputs;
  const last = outputs[outputs.length - 1];
  return last?.kind === kind
    ? [...outputs.slice(0, -1), { kind, text: last.text + text }]
    : [...outputs, { kind, text }];
}

/** A result in which there is nothing to see is left out. */
function addResult(outputs, result) {
  const shown = richResult(result);
  return showsSomething(shown)
    ? [...outputs, { kind: "result", result: shown }]
    : outputs;
}

function addError(outputs, error) {
  const text = errorText(error);
  return text
    ? [...outputs, { kind: "error", name: error.name ?? null, text }]
    : outputs;
}

/** One event of a run: `started`, `stdout`, `stderr`, `result` or `error`. */
export function applyCodeEvent(cell, name, payload = {}) {
  switch (name) {
    case "started":
      return {
        ...cell,
        status: "running",
        execId: payload.execId ?? null,
        newSession: Boolean(payload.created || payload.restarted),
      };
    case "stdout":
    case "stderr":
      return {
        ...cell,
        outputs: addText(cell.outputs, name, payload.data ?? payload.chunk),
      };
    case "result":
      return {
        ...cell,
        outputs: addResult(cell.outputs, payload),
      };
    case "error":
      return { ...cell, outputs: addError(cell.outputs, payload) };
    default:
      return cell;
  }
}

/** The outputs of a run whose events were not seen, from its whole answer. */
function outputsOf(answer) {
  let outputs = addText([], "stdout", String(answer.stdout ?? ""));
  if (Array.isArray(answer.results))
    outputs = answer.results.reduce(addResult, outputs);
  outputs = addText(outputs, "stderr", String(answer.stderr ?? ""));
  return addError(outputs, answer.error);
}

/** The run is over: `answer` says how it ended. */
export function finishCell(cell, answer, elapsedMs) {
  const incomplete = Boolean(answer.incomplete);
  const timedOut = Boolean(answer.timedOut);
  const stopped = Boolean(answer.cancelled || answer.interrupted) && !timedOut;
  const outputs = cell.outputs.length > 0 ? cell.outputs : outputsOf(answer);
  const failure = typeof answer.failure === "string" ? answer.failure : "";
  const raised = outputs.some((output) => output.kind === "error");
  let exitCode = typeof answer.exitCode === "number" ? answer.exitCode : null;
  if (exitCode === null && !incomplete)
    exitCode = raised || failure || timedOut || stopped ? 1 : 0;
  return {
    ...cell,
    status: "done",
    // Stopping Python raises KeyboardInterrupt in the cell: not its own error.
    outputs:
      timedOut || stopped
        ? outputs.filter((output) => output.name !== "KeyboardInterrupt")
        : outputs,
    executionCount:
      typeof answer.executionCount === "number" ? answer.executionCount : null,
    end: {
      exitCode,
      durationMs:
        typeof answer.durationMs === "number" ? answer.durationMs : elapsedMs,
      timedOut,
      stopped,
      incomplete,
      truncated: Boolean(answer.truncated),
      failure: failure || (incomplete ? INCOMPLETE_RUN_MESSAGE : ""),
    },
  };
}

/**
 * True when Python was started again since the last cell here that used it:
 * the sandbox says so, or its count of cells has gone back (somebody restarted
 * it in another window).
 */
export function lostVariables(cell, earlier) {
  const last = earlier.find((one) => one.kernel && !isCellLive(one));
  if (!cell.kernel || !last) return false;
  return (
    cell.newSession ||
    (cell.executionCount !== null &&
      last.executionCount !== null &&
      cell.executionCount <= last.executionCount)
  );
}

/** How a cell stands, in a word, and whether that is good news. */
export function cellStatus(cell) {
  if (cell.status === "resuming") return { label: "Resuming the sandbox…" };
  if (cell.status === "starting") return { label: "Starting…" };
  if (cell.status === "running") return { label: "Running…" };
  const { exitCode, timedOut, stopped, incomplete, failure } = cell.end;
  if (incomplete) return { label: "no exit status", good: false };
  if (timedOut) return { label: "timed out", good: false };
  if (stopped) return { label: "stopped" };
  if (failure) return { label: "Python stopped", good: false };
  const raised = cell.outputs.some((output) => output.kind === "error");
  if (cell.kernel && raised) return { label: "error", good: false };
  return { label: `exit ${exitCode}`, good: exitCode === 0 && !raised };
}

/** The lines under a finished cell that its output does not say. */
export function cellNotes(cell) {
  if (cell.status !== "done") return [];
  const { timedOut, stopped, failure, truncated } = cell.end;
  const notes = [];
  // Python's own last words already say it.
  if (failure && !cell.outputs.some((output) => output.name === "KernelDied"))
    notes.push(failure);
  if (timedOut)
    notes.push(
      `Stopped after ${cell.limit ? formatSeconds(cell.limit) : "its time limit"}. To give it longer, pick another time under "Stop after" and run it again.`,
    );
  if (stopped) notes.push("You stopped this cell.");
  if ((timedOut || stopped) && cell.kernel)
    notes.push("Variables set before that are kept.");
  if (truncated)
    notes.push("Output was truncated at the sandbox output limit.");
  return notes;
}

/**
 * True when this sandbox has no Python that keeps variables: its template has
 * none, or the deployment does not offer the call. Only then does a cell run
 * in a process of its own instead. Any other refusal (another cell is running,
 * the sandbox sleeps, the code is too long) is about this press and is shown.
 */
export function keepsNoVariables(error) {
  return (
    error?.code === "code_interpreter_unavailable" ||
    isRouteRefusedByGateway(error) ||
    error?.status === 404 ||
    error?.status === 405
  );
}

/** Why Python starts anew for each cell in this sandbox, and what to do. */
export function freshReason(error) {
  const each =
    "Each Python cell starts anew in this sandbox, so variables are not kept between cells and charts are not shown.";
  if (error?.code !== "code_interpreter_unavailable") return each;
  return error.detail?.reason === "image_without_kernel"
    ? `${each} Its image was built before Python sessions were added. Ask whoever runs this deployment to build the sandbox images again.`
    : `${each} Make a sandbox from the Python data template to keep them.`;
}

/** What a refused press of Run means: { kind: "busy" | "asleep" | "other", message }. */
export function runProblem(error) {
  if (error?.detail?.reason === "code_context_busy")
    return {
      kind: "busy",
      message:
        "Python in this sandbox is still running another cell: in another window, for a teammate, or one that did not stop yet. This cell was not run.",
    };
  if (error?.status === 409 && error.detail?.state === "hibernated")
    return {
      kind: "asleep",
      message:
        "This sandbox is hibernated, so the cell was not run. Resuming it keeps its files; variables from earlier cells are gone.",
    };
  return {
    kind: "other",
    message:
      error?.message ||
      "Could not execute code in this sandbox. Verify the sandbox is running.",
  };
}
