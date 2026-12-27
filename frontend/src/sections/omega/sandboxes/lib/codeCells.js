import { INCOMPLETE_RUN_MESSAGE } from "../api/sandboxesApi";
import { richResult, showsSomething } from "./richResult";
import { formatSeconds } from "./runOptions";
import { isRouteRefusedByGateway } from "./routeCapabilities";
import { isKilled, OUT_OF_MEMORY } from "./terminalText";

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
 *   stopAsked,     // Stop was pressed here
 *   stopping,      // when, while that Stop is on its way; else null
 *   restartAsked,  // Python was restarted here while the cell ran
 *   outputs,       // [{ n, kind: "stdout"|"stderr", text, box } |
 *                  //  { n, kind: "result", result: richResult(…) } |
 *                  //  { n, kind: "error", text }], `n` counts them and
 *                  // `box` is the `n` of the first text it is shown with
 *   cut,           // the first outputs are gone: there were too many
 *   executionCount, end }
 */
export const CELLS_KEPT = 50;

/** Outputs kept in one cell, as in the terminal: very many make a page slow. */
const OUTPUTS_KEPT = 2000;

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
  // It never will, so its Python session isn't asked for again.
  noSession: false,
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
    stopAsked: false,
    stopping: null,
    restartAsked: false,
    outputs: [],
    cut: false,
    executionCount: null,
    end: null,
  };
}

function errorText(error) {
  if (!error) return "";
  if (typeof error === "string") return error;
  if (error.name === "StdinNotImplementedError")
    return "Cells can't ask for input. Set the value in the code instead.";
  if (Array.isArray(error.traceback) && error.traceback.length > 0)
    return error.traceback.join("\n");
  return (
    [error.name, error.value].filter(Boolean).join(": ") || error.message || ""
  );
}

const lastOf = (outputs) => outputs[outputs.length - 1];
const add = (outputs, output) => [
  ...outputs,
  { n: (lastOf(outputs)?.n ?? -1) + 1, ...output },
];

/** Text goes on where it stopped; a result or an error is a block of its own. */
function addText(outputs, kind, text) {
  if (typeof text !== "string" || text === "") return outputs;
  const last = lastOf(outputs);
  if (last?.kind === kind)
    return [...outputs.slice(0, -1), { ...last, text: last.text + text }];
  return add(outputs, { kind, text, box: last?.box ?? (last?.n ?? -1) + 1 });
}

const isOnlyNote = ({ image, table, text, page }) =>
  !(image || table || text || page);

/**
 * A result in which there is nothing to see is left out. A chart that can't be
 * shown comes in several pieces: they get one note, the one that says most.
 */
function addResult(outputs, result) {
  const shown = richResult(result);
  if (!showsSomething(shown)) return outputs;
  const before = lastOf(outputs)?.result;
  let kept = outputs;
  if (before && isOnlyNote(before)) {
    if (before.piece && shown.piece) {
      if (isOnlyNote(shown) && shown.piece < before.piece) return outputs;
      kept = outputs.slice(0, -1);
    } else if (isOnlyNote(shown) && shown.note === before.note) return outputs;
  }
  return add(kept, { kind: "result", result: shown });
}

function addError(outputs, error) {
  const text = errorText(error);
  return text
    ? add(outputs, { kind: "error", name: error.name ?? null, text })
    : outputs;
}

const isPrinted = ({ kind }) => kind === "stdout" || kind === "stderr";

/**
 * The cell with these outputs, or with what is kept of them: the oldest text
 * goes first, so no chart, table or error is lost for the lines after it.
 */
function withOutputs(cell, outputs) {
  let over = outputs.length - OUTPUTS_KEPT;
  if (over <= 0) return { ...cell, outputs };
  const newest = outputs.length - 1;
  const kept = outputs.filter((output, at) => {
    if (over === 0 || at === newest || !isPrinted(output)) return true;
    over -= 1;
    return false;
  });
  return { ...cell, outputs: kept.slice(over), cut: true };
}

/** The outputs as they are drawn: text that belongs together in one list. */
export function boxesOf(outputs) {
  const boxes = [];
  for (const output of outputs) {
    const before = lastOf(boxes);
    if (output.box !== undefined && before?.[0].box === output.box)
      before.push(output);
    else boxes.push([output]);
  }
  return boxes;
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
      return withOutputs(
        cell,
        addText(cell.outputs, name, payload.data ?? payload.chunk),
      );
    case "result":
      return withOutputs(cell, addResult(cell.outputs, payload));
    case "error":
      // Stopping Python raises KeyboardInterrupt in the cell, and restarting it
      // ends the cell's Python: not the cell's own errors.
      return (cell.stopAsked && payload.name === "KeyboardInterrupt") ||
        (cell.restartAsked && payload.name === "KernelDied")
        ? cell
        : withOutputs(cell, addError(cell.outputs, payload));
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

/**
 * The way to a command broke inside the sandbox, or the sandbox could not start
 * it. Nobody stopped it, and the server's own reason says the most.
 */
function endNotKnown(answer) {
  if (typeof answer.error !== "string" || answer.timedOut || answer.cancelled)
    return answer;
  const why = answer.error.replace(/\.$/, "");
  return {
    incomplete: true,
    durationMs: answer.durationMs,
    truncated: answer.truncated,
    failure: `The end of this cell is not known: ${why}. It may have run in part, or not at all.`,
  };
}

/** The run is over: `said` is the sandbox's answer, how it ended. */
export function finishCell(cell, said, elapsedMs) {
  const answer = endNotKnown(said);
  const incomplete = Boolean(answer.incomplete);
  const timedOut = Boolean(answer.timedOut);
  const stopped = Boolean(answer.cancelled || answer.interrupted) && !timedOut;
  // A cell that lost its connection keeps what it showed until then.
  const outputs = cell.outputs.length > 0 ? cell.outputs : outputsOf(answer);
  let failure = typeof answer.failure === "string" ? answer.failure : "";
  // The sandbox can only guess why its Python is gone.
  if (failure && cell.restartAsked && !incomplete)
    failure = "You restarted Python while this cell was running.";
  const notItsOwn = new Set([
    (timedOut || stopped) && "KeyboardInterrupt",
    cell.restartAsked && "KernelDied",
  ]);
  const raised = outputs.some((output) => output.kind === "error");
  let exitCode = typeof answer.exitCode === "number" ? answer.exitCode : null;
  // Python's session gives no exit code. A process without one was killed.
  if (exitCode === null && !incomplete) {
    if (raised || failure || timedOut || stopped) exitCode = 1;
    else if (cell.kernel) exitCode = 0;
  }
  return {
    ...cell,
    status: "done",
    outputs: outputs.filter(({ name }) => !name || !notItsOwn.has(name)),
    executionCount:
      typeof answer.executionCount === "number" ? answer.executionCount : null,
    end: {
      exitCode,
      signal: typeof answer.signal === "string" ? answer.signal : null,
      durationMs:
        typeof answer.durationMs === "number" ? answer.durationMs : elapsedMs,
      timedOut,
      stopped,
      incomplete,
      // This page stopped waiting: how long it waited says nothing of the cell.
      gaveUp: Boolean(answer.gaveUp),
      truncated: Boolean(answer.truncated),
      failure: failure || (incomplete ? INCOMPLETE_RUN_MESSAGE : ""),
    },
  };
}

/**
 * True when Python was started again since the last cell here that used it:
 * the sandbox says so, or its count of cells has gone back (somebody restarted
 * it in another window). A cell that was cut off has no count of its own, but
 * Python counted it all the same.
 */
export function lostVariables(cell, earlier) {
  const before = earlier.filter((one) => one.kernel && one.execId !== null);
  if (!cell.kernel || before.length === 0) return false;
  if (cell.newSession) return true;
  if (cell.executionCount === null) return false;
  const counted = before.findIndex((one) => one.executionCount !== null);
  const least =
    counted === -1 ? before.length : before[counted].executionCount + counted;
  return cell.executionCount <= least;
}

/** Python said how the cell ended, so its variables are still there. */
const isEndKnown = (cell) => cell.kernel && cell.executionCount !== null;

/** How a cell stands, in a word, and whether that is good news. */
export function cellStatus(cell) {
  if (cell.status === "resuming") return { label: "Resuming the sandbox…" };
  if (cell.status === "starting") return { label: "Starting…" };
  if (cell.status === "running") return { label: "Running…" };
  const { exitCode, timedOut, stopped, incomplete, failure } = cell.end;
  if (incomplete) return { label: "no exit status", good: false };
  if (timedOut) return { label: "timed out", good: false };
  if (stopped)
    return {
      label:
        cell.kernel && cell.stopAsked && !isEndKnown(cell)
          ? "may still run"
          : "stopped",
    };
  if (failure) return { label: "Python stopped", good: false };
  const raised = cell.outputs.some((output) => output.kind === "error");
  if (cell.kernel && raised) return { label: "error", good: false };
  if (exitCode === null) return { label: "no exit code", good: false };
  return { label: `exit ${exitCode}`, good: exitCode === 0 && !raised };
}

// The sandbox sends about 1 MB of output per cell, and no word when it is full.
const MUCH_OUTPUT = 500_000;
// The connection ends a little before a cell that runs for the longest time.
const NEAR_LIMIT = 0.98;

function liveNotes(cell) {
  const printed = cell.outputs.reduce(
    (sum, { text }) => sum + (text?.length ?? 0),
    0,
  );
  return printed > MUCH_OUTPUT
    ? [
        "This cell prints a lot. Only the first part of very long output is shown; the cell goes on.",
      ]
    : [];
}

/** The lines under a cell that its output does not say. */
export function cellNotes(cell) {
  if (cell.status !== "done") return liveNotes(cell);
  const {
    timedOut,
    stopped,
    failure,
    truncated,
    incomplete,
    gaveUp,
    durationMs,
    exitCode,
    signal,
  } = cell.end;
  const limit = cell.limit ? formatSeconds(cell.limit) : null;
  const notes = [];
  // Python's own last words already say it.
  if (failure && !cell.outputs.some((output) => output.name === "KernelDied"))
    notes.push(failure);
  if (
    incomplete &&
    !gaveUp &&
    limit &&
    durationMs > cell.limit * 1000 * NEAR_LIMIT
  )
    notes.push(
      `That was about its time limit of ${limit}, so it was most likely stopped then.`,
    );
  if (!incomplete && exitCode === null)
    notes.push(`Ended without an exit code${signal ? ` (${signal})` : ""}.`);
  if (!cell.kernel && !stopped && !timedOut && isKilled(cell.end))
    notes.push(OUT_OF_MEMORY);
  // Python may go on although it was told to stop.
  const mayRun = cell.kernel && !isEndKnown(cell);
  if (timedOut)
    notes.push(
      `${mayRun ? "Told to stop" : "Stopped"} after ${limit ?? "its time limit"}. To give it longer, pick another time under "Stop after" and run it again.`,
    );
  if (stopped)
    notes.push(
      cell.stopAsked
        ? `You ${mayRun ? "asked this cell to stop" : "stopped this cell"}.`
        : "This cell was stopped from outside this page, or its sandbox went to sleep, which clears the variables.",
    );
  if (cell.kernel && (timedOut || (stopped && cell.stopAsked)))
    notes.push(
      isEndKnown(cell)
        ? "Variables set before that are kept."
        : "Python did not confirm that the code has ended. If the next cell is refused because Python is busy, restart Python; that clears the variables.",
    );
  if (truncated)
    notes.push(
      cell.kernel
        ? "Output was truncated at the sandbox output limit. A chart or result that came after that may be missing too: print less, or save it to a file and download it from Files."
        : "Output was truncated at the sandbox output limit.",
    );
  return notes;
}

/**
 * True when nobody can say whether the code ran: the connection was lost, or
 * the gateway stopped waiting. Such a cell is kept, and not offered again.
 */
export const isAnswerLost = (error) =>
  !error?.status ||
  error.status === 504 ||
  error.code === "omega_remote_unreachable";

/** This sandbox never has a Python that keeps variables. */
export const hasNoSession = (error) =>
  error?.code === "code_interpreter_unavailable" ||
  isRouteRefusedByGateway(error);

/**
 * True when the call for that Python can't be made: there is none, or the
 * deployment does not know the call. Only then does a cell run in a process of
 * its own instead. Any other refusal (another cell is running, the sandbox
 * sleeps, the code is too long) is about this press and is shown.
 */
export const keepsNoVariables = (error) =>
  hasNoSession(error) || error?.status === 404 || error?.status === 405;

/** The one reason that says for sure that no code ran. */
const NOT_STARTED = "kernel_failed";

/** Python was asked, and did not come up or did not answer. */
const PYTHON_FAILED = new Set([
  NOT_STARTED,
  "bridge_failed",
  "timeout",
  "no_answer",
]);

/** Why Python starts anew for each cell in this sandbox, and what to do. */
export function freshReason(error) {
  const each =
    "Each Python cell starts anew in this sandbox, so variables are not kept between cells and charts are not shown.";
  if (error?.code !== "code_interpreter_unavailable") return each;
  return error.detail?.reason === "image_without_kernel"
    ? `${each} Its image was built before Python sessions were added. Ask whoever runs this deployment to build the sandbox images again.`
    : `${each} Make a sandbox from the Python data template to keep them.`;
}

/**
 * What a refused press of Run means: { kind, message }, where `kind` says what
 * the page offers: "busy" and "broken" a restart of Python, "asleep" to resume,
 * "refused" nothing (the same person gets the same answer), "other" to press
 * again, "restart" only a restart of Python (restartProblem).
 */
export function runProblem(error) {
  const reason = error?.detail?.reason;
  if (reason === "code_context_busy")
    return {
      kind: "busy",
      message:
        "Python in this sandbox is still running a cell: in another window, one that did not stop yet, or this one if the connection broke just now.",
    };
  if (PYTHON_FAILED.has(reason))
    return {
      kind: "broken",
      message:
        reason === NOT_STARTED
          ? "Python did not start in this sandbox, so the cell was not run. Try again, or restart Python if it keeps failing."
          : "Python in this sandbox did not answer, so it is not known whether the cell ran. Look for what it was to do before you try again, or restart Python if it keeps failing.",
    };
  if (error?.status === 409 && error.detail?.state === "hibernated")
    return {
      kind: "asleep",
      message:
        "This sandbox is hibernated, so the cell was not run. Resuming it keeps its files; variables from earlier cells are gone.",
    };
  return {
    kind: error?.status === 403 ? "refused" : "other",
    message:
      error?.message ||
      "Could not execute code in this sandbox. Verify the sandbox is running.",
  };
}

/** What a failed "Restart Python" means. No cell was meant to run. */
export function restartProblem(error) {
  if (error?.status === 409 && error.detail?.state === "hibernated")
    return {
      kind: "refused",
      message:
        "This sandbox is hibernated, so no Python runs in it. The next cell starts a new one.",
    };
  const why = PYTHON_FAILED.has(error?.detail?.reason)
    ? "It did not start again."
    : error?.message;
  return {
    kind: error?.status === 403 ? "refused" : "restart",
    message: ["Python could not be restarted.", why].filter(Boolean).join(" "),
  };
}
