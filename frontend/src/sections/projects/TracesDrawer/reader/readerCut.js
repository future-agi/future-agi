import { useLayoutEffect, useRef, useState } from "react";
import { count } from "./readerText";

// Cutting a long message of the user in its middle: its first lines say what
// it is, its last ones ask. Where words of it are quoted, those stand in the
// place of the last lines, and what follows them is folded away as well. How
// high a message is drawn is known only in the page, for letters of another
// script are wider, so it is measured there before it is painted.

const LINE = 22;
const EDGE = 4;

/** How many lines of a message stay, and by how much more than that it may be
 * higher and still stand whole: half a dozen lines are not worth a fold. */
export const USUAL = { rows: 8, slack: 300 };

/**
 * What of a message is folded away: `[{from, to, lines}]` in characters.
 * `text` is all of it, `bottom(k)` how far down the line of the character `k`
 * ends, `tall` how high all of it is, and `quote` how far down the first words
 * begin that are quoted.
 */
export function cutsOf({ text, bottom, tall, rows, slack, quote = null }) {
  if (tall <= rows * LINE + slack) return [];
  let head = 1;
  if (rows > 5) head = 3;
  else if (rows > 3) head = 2;
  const tail = rows - head - 1;
  // The first character of a line below `px`.
  const firstBelow = (px) => {
    let a = 0;
    let z = text.length;
    while (a < z) {
      const c = (a + z) >> 1;
      if (bottom(c) > px) z = c;
      else a = c + 1;
    }
    return a;
  };
  const back = (k) => {
    let at = k;
    while (at > 0 && /\s/.test(text[at - 1])) at -= 1;
    return at;
  };
  const on = (k) => {
    let at = k;
    while (at < text.length && /\s/.test(text[at])) at += 1;
    return at;
  };
  const from = back(firstBelow(head * LINE + EDGE));
  const last = tall - tail * LINE;
  const start =
    quote === null || quote < head * LINE - EDGE
      ? last
      : Math.min(last, quote - 2);
  const to = on(firstBelow(start + EDGE));
  const end = start + tail * LINE;
  const rest = end + LINE < tall ? back(firstBelow(end + EDGE)) : text.length;
  return [
    { from, to },
    { from: rest, to: text.length },
  ]
    .filter((one) => one.to > one.from)
    .map((one) => {
      // From the first word that is folded to the last one: the break before
      // it still stands on the line above.
      const high = bottom(back(one.to) - 1) - bottom(on(one.from));
      const blank = text
        .slice(one.from, one.to)
        .trim()
        .match(/\n(?=[ \t]*\n)/g);
      const lines = Math.round(high / LINE) + 1 - (blank?.length ?? 0);
      return { ...one, lines: Math.max(1, lines) };
    })
    .filter((one) => one.lines > 2);
}

// The text of an element, and how far down the line of each character ends.
function measured(box) {
  const nodes = [];
  let text = "";
  const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT, {
    // Letters of quotes and the arrows of folds are none of the message.
    acceptNode: (node) =>
      node.parentElement.closest(".fn, .more")
        ? NodeFilter.FILTER_REJECT
        : NodeFilter.FILTER_ACCEPT,
  });
  while (walker.nextNode()) {
    nodes.push({ at: text.length, node: walker.currentNode });
    text += walker.currentNode.data;
  }
  const top = box.getBoundingClientRect().top;
  const range = document.createRange();
  const bottom = (k) => {
    const part = nodes.findLast((one) => one.at <= k) ?? nodes[0];
    const at = Math.min(k - part.at, part.node.data.length - 1);
    range.setStart(part.node, Math.max(0, at));
    range.setEnd(part.node, Math.max(0, at) + 1);
    return range.getBoundingClientRect().bottom - top;
  };
  return { text, bottom };
}

const NONE = [];
/**
 * The cuts of the message drawn in `ref`, as MarkedText takes them, for as
 * long as it is not `whole`: measured again when its width, its words
 * (`stamp`) or the lines it may have change.
 */
export default function useMiddleCut(
  ref,
  { whole, stamp, rows = USUAL.rows, slack = USUAL.slack },
) {
  const [width, setWidth] = useState(0);
  const [cut, setCut] = useState(NONE);
  // What was measured last, beside the cuts it gave: most messages have none,
  // and are not drawn a second time for that.
  const made = useRef(null);
  const key = whole ? null : `${stamp}|${width}|${rows}|${slack}`;
  const measuring = key !== null && made.current !== key;
  useLayoutEffect(() => {
    const box = ref.current;
    if (!measuring || !box) return;
    made.current = key;
    const tall = box.scrollHeight;
    let cuts = NONE;
    if (tall > rows * LINE + slack) {
      const { text, bottom } = measured(box);
      const quote = box.querySelector(".q[data-v]:not(.door)");
      cuts = cutsOf({
        text,
        bottom,
        tall,
        rows,
        slack,
        quote: quote
          ? quote.getBoundingClientRect().top - box.getBoundingClientRect().top
          : null,
      }).map((one) => ({ ...one, label: count(one.lines, "more line") }));
    }
    setCut(cuts.length ? cuts : NONE);
  }, [ref, measuring, key, rows, slack]);
  // The room is that of the column, not of the bubble, which shrinks with what
  // is folded away in it.
  const seen = useRef(0);
  useLayoutEffect(() => {
    const room = ref.current?.closest(".ask");
    if (!room || typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(([entry]) => {
      const next = Math.round(entry.contentRect.width);
      if (next && next !== seen.current) {
        // The first time says what was measured already.
        if (seen.current) setWidth(next);
        seen.current = next;
      }
    });
    observer.observe(room);
    return () => observer.disconnect();
  }, [ref]);
  return measuring || whole ? NONE : cut;
}
