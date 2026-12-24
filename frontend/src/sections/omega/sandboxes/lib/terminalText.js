/**
 * What the sandbox terminal shows, as pure functions. Each line that is typed
 * runs as one command of its own (`POST .../exec`), so the page has to follow
 * the folder, and output arrives in pieces that may end in the middle of a row.
 */
import { formatMs } from "./format";
import {
  formatByteCap,
  formatSeconds,
  timeLimits,
  WORKSPACE_ROOT,
} from "./runOptions";

/** How much stays on the page: a page of very many blocks gets slow. */
const BLOCKS_KEPT = 2000;
const CHARS_KEPT = 3_200_000;
const BLOCK_CHARS = 8000;

let made = 0;
export function newBlock(kind, text, column = 0) {
  made += 1;
  return { id: `line-${made}`, kind, text, column };
}

const EARLIER = {
  id: "line-earlier",
  kind: "system",
  text: "[earlier output is not shown]",
  column: 0,
};

/** The newest blocks that fit, and a line that says when some are gone. */
function kept(blocks) {
  let from = blocks.length;
  let chars = 0;
  while (from > 0 && blocks.length - from < BLOCKS_KEPT && chars < CHARS_KEPT) {
    from -= 1;
    chars += blocks[from].text.length;
  }
  return from === 0 ? blocks : [EARLIER, ...blocks.slice(from)];
}

const ERASE_LINE = "\u0000";
const ERASE_REST = "\u0001";
/* eslint-disable no-control-regex */
/**
 * The codes that say nothing on a page: colours and the like, a link or a title
 * (it ends with BEL or with ESC \, on the row where it starts), another set of
 * letters. Anything else after an ESC stays: it may be what was printed.
 */
const CODES =
  /\u001b(?:\[[0-?]*(?: q|[!$]p|[@-~])|[\]P^_][^\u0007\u001b\n\r]*(?:\u0007|\u001b\\)|[()][0AB]|[78=>])/g;
const cleaned = (raw) =>
  String(raw ?? "")
    .replace(/[\u0000\u0001]/g, "")
    .replace(/\u001b\[2K/g, ERASE_LINE)
    .replace(/\u001b\[0?K/g, ERASE_REST)
    .replace(/\u001b\[[01]?G/g, "\r")
    .replace(CODES, "")
    .replace(/\r+(\n?)/g, (_, end) => end || "\r");
const PARTS = /([\n\r\u0000\u0001])/;
/** The start of a code whose end may come with the next piece. */
const UNFINISHED =
  /\u001b(?:\[[0-?]{0,60}|[\]P^_][^\u0007\u001b\n\r]{0,4000}\u001b?)?$/;
const HOLDS_TEXT = /^\u001b[\]P^_]/;
/* eslint-enable no-control-regex */

/**
 * Writes a piece of output after `text`, whose last row has the cursor at
 * `column`. A carriage return goes back to the start of the row, so a progress
 * bar stays on one row.
 */
function write(text, column, piece) {
  const start = text.lastIndexOf("\n") + 1;
  const done = [text.slice(0, start)];
  let row = text.slice(start);
  let at = column;
  for (const part of piece.split(PARTS)) {
    if (part === "\n") {
      done.push(row, "\n");
      row = "";
      at = 0;
    } else if (part === "\r") at = 0;
    else if (part === ERASE_LINE) row = " ".repeat(at);
    else if (part === ERASE_REST) row = row.slice(0, at);
    else if (part) {
      const rest = row.slice(at + part.length);
      // An emoji is two units long: never leave its second half.
      row = row.slice(0, at) + part + rest.replace(/^[\uDC00-\uDFFF]/, "");
      at += part.length;
    }
  }
  return { text: done.join("") + row, column: at };
}

/**
 * The blocks with one more piece of what a command printed. A code that is not
 * finished yet may turn out to be plain text, so its text is shown at once.
 * `before` is the block without it, for when the rest of the code comes.
 */
export function addOutput(blocks, kind, raw) {
  const last = blocks[blocks.length - 1];
  const before = last?.kind === kind ? last.before : undefined;
  const held = before?.start ?? "";
  const all = `${held}${raw ?? ""}`;
  const start = UNFINISHED.exec(all)?.[0] ?? "";
  const piece = cleaned(all.slice(0, all.length - start.length));
  if (!piece && start === held) return blocks;
  const joins =
    before ||
    (last?.kind === kind &&
      (!last.text.endsWith("\n") || last.text.length < BLOCK_CHARS));
  const from = before ?? (joins ? last : { text: "", column: 0 });
  const sure = write(from.text, from.column, piece);
  const shown = HOLDS_TEXT.test(start)
    ? write(sure.text, sure.column, cleaned(start))
    : sure;
  const now = { ...shown, before: start ? { ...sure, start } : undefined };
  return joins
    ? [...blocks.slice(0, -1), { ...last, ...now }]
    : kept([...blocks, { ...newBlock(kind), ...now }]);
}

/** A whole text as it stands in a terminal when all of it has been written. */
export function asWritten(raw) {
  if (!raw.includes("\r") && !raw.includes("\u001b")) return raw;
  const start = UNFINISHED.exec(raw)?.[0] ?? "";
  return write("", 0, cleaned(raw.slice(0, raw.length - start.length))).text;
}

/** The blocks with a line of the page's own, or the typed command. */
export const addLine = (blocks, kind, text) =>
  kept([...blocks, newBlock(kind, text)]);

const PLAIN_CD =
  /^cd(\s+--)?(?:\s+("[^"$`\\]*"|'[^']*'|(?:\\.|[^\s;&|<>()$`*?"'\\{}[\]])+))?\s*;?$/;

/**
 * Where a line that is only a `cd` leads: { folder }, or { outside: true } for
 * a folder that is not in /workspace, where no command can start. null when the
 * line is anything else, or its target can't be read without the shell.
 */
export function folderAfter(folder, line) {
  const match = PLAIN_CD.exec(line.trim());
  if (!match || match[0].includes("\n")) return null;
  const [, dashes, typed = "~"] = match;
  // For the shell this starts a comment.
  if (typed.startsWith("#")) return null;
  if (typed.startsWith("~")) return { outside: true };
  const target = /^["']/.test(typed)
    ? typed.slice(1, -1)
    : typed.replace(/\\(.)/g, "$1");
  // An option of cd, or the folder before this one.
  if (target === "-" || (target.startsWith("-") && !dashes)) return null;
  const steps = target.startsWith("/") ? [] : folder.split("/").filter(Boolean);
  for (const step of target.split("/")) {
    if (step === "..") steps.pop();
    else if (step && step !== ".") steps.push(step);
  }
  const next = `/${steps.join("/")}`;
  return next === WORKSPACE_ROOT || next.startsWith(`${WORKSPACE_ROOT}/`)
    ? { folder: next }
    : { outside: true };
}

/** True for a line that starts with `cd`, however it goes on. */
export const startsWithCd = (line) => /^cd(?:\s|;|$)/.test(line.trim());

/** True when nothing else stands with it: no other command and no other line. */
export const isAlone = (line) => !/[;&|\n]/.test(line.trim());

/** What an end without an exit code says, or 137, which a shell makes of it. */
export const isKilled = ({ exitCode, signal }) =>
  signal === "SIGKILL" || exitCode === 137;
export const OUT_OF_MEMORY =
  "A program is killed like this when the sandbox runs out of memory.";

/** What the end of a command says that its output does not, line by line. */
export function endLines(exit, { limit, caps }) {
  const longest = timeLimits(caps)?.max;
  let longer = "";
  if (limit && limit < longest)
    longer =
      ' To give it longer, pick another time under "Stop after" and run it again.';
  else if (limit) longer = " This is the longest time here.";
  const took = Number.isFinite(exit.durationMs)
    ? ` · ${formatMs(exit.durationMs)}`
    : "";
  const lines = [];
  if (exit.timedOut) {
    lines.push({
      kind: "stderr",
      text: `[stopped at the time limit${limit ? ` of ${formatSeconds(limit)}` : ""}]${longer}`,
    });
  } else if (exit.cancelled) {
    lines.push({ kind: "system", text: `[stopped${took}]` });
  } else if (exit.error) {
    // The sandbox lost sight of it, for example when its connection broke, or
    // could not even start it: the answer is the same for both.
    lines.push({
      kind: "stderr",
      text: `[the end of this command is not known: ${exit.error}${took}] It may have run in part, or not at all.`,
    });
  } else if (typeof exit.exitCode !== "number") {
    // Killed: without this it would look like a good end.
    lines.push({
      kind: "stderr",
      text: `[ended without an exit code${exit.signal ? ` (${exit.signal})` : ""}${took}]${isKilled(exit) ? ` ${OUT_OF_MEMORY}` : ""}`,
    });
  } else if (exit.exitCode !== 0) {
    lines.push({
      kind: "stderr",
      text: `[exit ${exit.exitCode}${took}]${isKilled(exit) ? ` ${OUT_OF_MEMORY}` : ""}`,
    });
  }
  if (exit.truncated) {
    const cap = formatByteCap(caps?.exec?.maxOutputBytes);
    lines.push({
      kind: "stderr",
      text: `[output cut${cap ? ` after ${cap}` : ""}] The end is missing here. To keep all of it, send it to a file: command > output.txt 2>&1`,
    });
  }
  return lines;
}
