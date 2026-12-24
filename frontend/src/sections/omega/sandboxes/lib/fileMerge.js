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

/**
 * Only what lies between the lines both start with and both end with needs a
 * comparison. So a log that has grown takes no time, however long it is.
 */
function compare(before, after) {
  const old = linesOf(before);
  const now = linesOf(after);
  const most = Math.min(old.length, now.length);
  let head = 0;
  while (head < most && old[head] === now[head]) head += 1;
  let tail = 0;
  while (
    tail < most - head &&
    old[old.length - 1 - tail] === now[now.length - 1 - tail]
  )
    tail += 1;
  const removed = old.slice(head, old.length - tail);
  const added = now.slice(head, now.length - tail);
  const changes =
    removed.length > 0 && added.length > 0
      ? diffArrays(removed, added, { timeout: COMPARE_MS })
      : [
          { removed: true, value: removed },
          { added: true, value: added },
        ];
  return (
    changes &&
    [
      { value: old.slice(0, head) },
      ...changes,
      { value: old.slice(old.length - tail) },
    ].filter((part) => part.value.length > 0)
  );
}

/**
 * What turned `before` into `after`: each item replaces the lines
 * [start, end) of `before` with `lines`. Null when the two could not be
 * compared in time.
 */
export function edits(before, after) {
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
      open.lines = open.lines.concat(part.value);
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
 * started from; `others` is what the other one changed in it (`edits`).
 */
export function mergeTexts(base, mine, others) {
  const ours = others && edits(base, mine);
  if (!ours || !others) return null;
  const extra = others.filter(
    (edit) => !ours.some((own) => sameEdit(own, edit)),
  );
  if (extra.some((edit) => ours.some((own) => collide(own, edit)))) return null;
  const lines = linesOf(base);
  const pieces = [];
  let at = 0;
  [...ours, ...extra]
    .sort((a, b) => a.start - b.start || a.end - b.end)
    .forEach((edit) => {
      pieces.push(lines.slice(at, edit.start), edit.lines);
      at = edit.end;
    });
  return pieces
    .concat([lines.slice(at)])
    .flat()
    .join("\n");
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
 * A browser's text box turns every line end into \n. A file whose lines end in
 * \r\n (made on Windows) is edited with \n and gets its own line ends back when
 * it is saved, so changing one word doesn't change every line. When a program
 * has added some lines with \n, the line ends of most lines count.
 */
export function usesCrlf(content) {
  const ends = content.match(/\r?\n/g) ?? [];
  const windows = ends.filter((end) => end === "\r\n").length;
  return windows * 2 > ends.length;
}

export const toEditorText = (content) => content.replace(CRLF, "\n");

export const fromEditorText = (text, crlf) =>
  crlf ? text.replace(CRLF, "\n").replace(/\n/g, "\r\n") : text;
