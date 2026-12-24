/**
 * What the sandbox terminal shows, as pure functions. Each line that is typed
 * runs as one command of its own (`POST .../exec`), so the page has to follow
 * the folder, and output arrives in pieces that may end in the middle of a row.
 */
import { formatMs } from "./format";
import { formatByteCap, formatSeconds, WORKSPACE_ROOT } from "./runOptions";

/** Blocks of output kept; more than all the output one command may give. */
export const BLOCKS_KEPT = 400;
const BLOCK_CHARS = 8000;

let made = 0;
export function newBlock(kind, text, column = 0) {
  made += 1;
  return { id: `line-${made}`, kind, text, column };
}

const ERASE_LINE = "\u0000";
const ERASE_REST = "\u0001";
/* eslint-disable no-control-regex */
const cleaned = (raw) =>
  String(raw ?? "")
    .replace(/[\u0000\u0001]/g, "")
    .replace(/\u001b\[2K/g, ERASE_LINE)
    .replace(/\u001b\[0?K/g, ERASE_REST)
    .replace(/\u001b\[[0-9;?]*[a-zA-Z]|\u001b\][^\u0007]*\u0007/g, "")
    .replace(/\r+\n/g, "\n");
const PARTS = /([\n\r\u0000\u0001])/;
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
      row = row.slice(0, at) + part + row.slice(at + part.length);
      at += part.length;
    }
  }
  return { text: done.join("") + row, column: at };
}

/** The blocks with one more piece of what a command printed. */
export function addOutput(blocks, kind, raw) {
  const piece = cleaned(raw);
  if (!piece) return blocks;
  const last = blocks[blocks.length - 1];
  const open = last?.kind === kind && !last.text.endsWith("\n");
  const joins = last?.kind === kind && (open || last.text.length < BLOCK_CHARS);
  const written = joins
    ? write(last.text, last.column, piece)
    : write("", 0, piece);
  if (joins) return [...blocks.slice(0, -1), { ...last, ...written }];
  return [...blocks, newBlock(kind, written.text, written.column)].slice(
    -BLOCKS_KEPT,
  );
}

/** The blocks with a line of the page's own, or the typed command. */
export const addLine = (blocks, kind, text) =>
  [...blocks, newBlock(kind, text)].slice(-BLOCKS_KEPT);

const PLAIN_CD =
  /^cd(?:\s+(?:--\s+)?("[^"$`\\]*"|'[^']*'|[^\s;&|<>()$`*?"'\\{}[\]]+))?\s*;?$/;

/**
 * Where a line that is only a `cd` leads: { folder }, or { outside: true } for
 * a folder that is not in /workspace, where no command can start. null when the
 * line is anything else, or its target can't be read without the shell.
 */
export function folderAfter(folder, line) {
  const match = PLAIN_CD.exec(line.trim());
  if (!match) return null;
  const target = (match[1] ?? "~").replace(/^(["'])(.*)\1$/, "$2");
  const home = !/^["']/.test(match[1] ?? "") && /^~/.test(target);
  if (home) return { outside: true };
  if (target === "-") return null;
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

/** What the end of a command says that its output does not, line by line. */
export function endLines(exit, { limit, caps }) {
  const took = Number.isFinite(exit.durationMs)
    ? ` · ${formatMs(exit.durationMs)}`
    : "";
  const lines = [];
  if (exit.timedOut) {
    lines.push({
      kind: "stderr",
      text: `[stopped at the time limit${limit ? ` of ${formatSeconds(limit)}` : ""}] To give it longer, pick another time under "Stop after" and run it again.`,
    });
  } else if (exit.cancelled) {
    lines.push({ kind: "system", text: `[stopped${took}]` });
  } else if (typeof exit.exitCode === "number" && exit.exitCode !== 0) {
    lines.push({ kind: "stderr", text: `[exit ${exit.exitCode}${took}]` });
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
