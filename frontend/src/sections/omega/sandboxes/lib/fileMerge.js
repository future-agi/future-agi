/**
 * Comparing and joining versions of one text file, line by line. Pure, so it
 * is unit-tested. Used when a file in a sandbox changed while somebody was
 * editing it in the page.
 */
import { diffArrays } from "diff";

/** Two files with nothing in common would take very long to compare. */
const COMPARE_MS = 1000;
/** Unchanged lines shown around each change. */
const CONTEXT_LINES = 2;

const linesOf = (text) => text.split("\n");

function compare(before, after) {
  return diffArrays(linesOf(before), linesOf(after), { timeout: COMPARE_MS });
}

/**
 * What turned `before` into `after`: each item replaces the lines
 * [start, end) of `before` with `lines`. Null when the two could not be
 * compared in time.
 */
function edits(before, after) {
  const parts = compare(before, after);
  if (!parts) return null;
  const found = [];
  let at = 0;
  let open = null;
  parts.forEach((part) => {
    if (!part.added && !part.removed) {
      at += part.value.length;
      open = null;
      return;
    }
    if (!open) {
      open = { start: at, end: at, lines: [] };
      found.push(open);
    }
    if (part.removed) {
      at += part.value.length;
      open.end = at;
    } else {
      open.lines.push(...part.value);
    }
  });
  return found;
}

const sameEdit = (a, b) =>
  a.start === b.start &&
  a.end === b.end &&
  a.lines.length === b.lines.length &&
  a.lines.every((line, index) => line === b.lines[index]);

/** Two edits that touch the same lines, or add lines at the same place. */
const collide = (a, b) =>
  (a.start < b.end && b.start < a.end) ||
  (a.start === a.end && b.start === b.end && a.start === b.start);

/**
 * One text with both people's changes, or null when they changed the same
 * lines (or the texts are too different to compare). `base` is the text both
 * started from.
 */
export function mergeTexts(base, mine, theirs) {
  const ours = edits(base, mine);
  const others = edits(base, theirs);
  if (!ours || !others) return null;
  const extra = others.filter(
    (edit) => !ours.some((own) => sameEdit(own, edit)),
  );
  if (extra.some((edit) => ours.some((own) => collide(own, edit)))) return null;
  const lines = linesOf(base);
  [...ours, ...extra]
    .sort((a, b) => b.start - a.start || b.end - a.end)
    .forEach((edit) =>
      lines.splice(edit.start, edit.end - edit.start, ...edit.lines),
    );
  return lines.join("\n");
}

/**
 * The changed lines between two texts with a little of what is around them:
 * [{ kind: "added" | "removed" | "same" | "gap", text }]. A gap stands for
 * unchanged lines left out. Null when the two could not be compared in time.
 */
export function changedLines(before, after) {
  const parts = compare(before, after);
  if (!parts) return null;
  const rows = [];
  parts.forEach((part, index) => {
    if (part.added || part.removed) {
      const kind = part.added ? "added" : "removed";
      part.value.forEach((text) => rows.push({ kind, text }));
      return;
    }
    const head = index === 0 ? 0 : CONTEXT_LINES;
    const tail = index === parts.length - 1 ? 0 : CONTEXT_LINES;
    const same = (text) => ({ kind: "same", text });
    if (part.value.length <= head + tail) {
      rows.push(...part.value.map(same));
      return;
    }
    rows.push(...part.value.slice(0, head).map(same));
    rows.push({ kind: "gap", text: "" });
    rows.push(...part.value.slice(part.value.length - tail).map(same));
  });
  return rows;
}

const CRLF = /\r\n/g;

/**
 * A browser's text box turns every line end into \n. A file whose lines all
 * end in \r\n (made on Windows) is edited with \n and gets its own line ends
 * back when it is saved, so changing one word doesn't change every line.
 */
export function usesCrlf(content) {
  const ends = content.match(/\r?\n/g);
  return Boolean(ends) && ends.every((end) => end === "\r\n");
}

export const toEditorText = (content) =>
  usesCrlf(content) ? content.replace(CRLF, "\n") : content;

export const fromEditorText = (text, crlf) =>
  crlf ? text.replace(CRLF, "\n").replace(/\n/g, "\r\n") : text;
