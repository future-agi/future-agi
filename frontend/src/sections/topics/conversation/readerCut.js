import { inWords } from "./readerWords";

// Cutting the long messages of the user, in the page: how high a message is
// drawn is known only there. A cut one shows the part that matters: the words
// the reading quotes, or else its end, for a long message ends with what it
// asks; code alone shows how it begins. The part is moved into sight by a
// scroll of the box that holds it, so the text stays whole, for a copy and
// for the browser's search.

const LINE = 22;
const CODE_LINE = 18;
const EDGE = 4;

const topOf = (el) => el.getBoundingClientRect().top;
const bottomOf = (el) => el.getBoundingClientRect().bottom;

/**
 * Where a cut message begins, in pixels from its top: `{from, off}`, `off`
 * when its first line stands above the part, and `more`, by how much it is
 * higher than its lines. `full` is how high all of it is,
 * `rows` how many lines may show, `eye` ({top, bottom}) the words that
 * matter, `line` how high the lines around them are; without them the end
 * matters, or where that is code (`head`) the beginning.
 */
export function partOf({ full, rows, eye = null, line = LINE, head = false }) {
  const room = rows * LINE;
  const start = { from: 0, off: false };
  if (full <= room + EDGE) return start;
  if (eye ? eye.bottom <= room + EDGE : head) return start;
  // One line goes to the message's first.
  const left = room - LINE;
  const last = Math.max(0, full - left);
  if (!eye) return { from: last, off: true };
  const spare = Math.floor((left - (eye.bottom - eye.top) + EDGE) / line);
  // A line after the words, then up to two before them.
  const before = Math.max(0, Math.min(2, spare - 1));
  const from = eye.top - before * line;
  if (from <= last) return { from: Math.max(0, from), off: true };
  // At the message's end it begins with a whole line too, though a letter
  // makes the last line a little higher than the others.
  const whole = from - Math.ceil((from - last) / line) * line;
  const more = Math.ceil(last - whole);
  if (whole < 0 || more > line / 2) return { from: last, off: true };
  return { from: whole, off: true, more };
}

const quotesIn = (win) => [
  ...win.querySelectorAll(".q[data-v]:not(.door):not([data-v='asked'])"),
];
// The words that matter: a quote, what was asked for, a name of the sentence.
const eyeOf = (win) =>
  quotesIn(win)[0] ??
  win.querySelector(".q[data-v='asked']") ??
  win.querySelector(".q[data-v]");

/** Whether an element of a message is outside of the part that shows. */
export const isCutOff = (win, el) =>
  topOf(el) < topOf(win) - EDGE || bottomOf(el) > bottomOf(win) + EDGE;

/**
 * Cuts these messages: `[{ask, rows, slack}]`, `rows` the lines one may show
 * and `slack` how much more than that it may be high and still stand whole.
 * How high one is as typed is measured once for each `stamp` (a width, the
 * letters) and kept in `heights`. The way to the rest says which quotes are
 * out of sight.
 */
export function cutMessages(list, { heights, stamp }) {
  const all = list
    .map((one) => ({ ...one, win: one.ask.querySelector(".win") }))
    .filter((one) => one.win);
  const fresh = all.filter(({ ask }) => heights.get(ask)?.stamp !== stamp);
  fresh.forEach(({ ask }) => ask.removeAttribute("data-cut"));
  fresh.forEach(({ ask, win }) =>
    heights.set(ask, { stamp, full: win.scrollHeight }),
  );
  all.forEach(({ ask, win, rows, slack }) => {
    const long = heights.get(ask).full > rows * LINE + slack;
    ask.toggleAttribute("data-long", long);
    ask.toggleAttribute("data-cut", long && !("whole" in ask.dataset));
    ask.removeAttribute("data-off");
    ask.removeAttribute("data-goes-on");
    ask.style.setProperty("--rows", rows);
    win.scrollTop = 0;
  });
  all.forEach(({ ask, win, rows }) => {
    const label = ask.querySelector(".hides");
    if (!ask.hasAttribute("data-cut")) {
      if (label) label.textContent = "";
      return;
    }
    const mark = eyeOf(win);
    const line = mark?.closest(".mono") ? CODE_LINE : LINE;
    let eye = null;
    if (mark) {
      // The line the words stand on, not only their letters.
      const first = mark.getClientRects()[0] ?? mark.getBoundingClientRect();
      const top = first.top - topOf(win) - (line - first.height) / 2;
      eye = { top, bottom: Math.max(bottomOf(mark) - topOf(win), top + line) };
    }
    const code = win.querySelector(".mono")?.textContent.trimEnd();
    const head = Boolean(code) && win.textContent.trimEnd().endsWith(code);
    const full = win.scrollHeight;
    const {
      from,
      off,
      more = 0,
    } = partOf({ full, rows, eye, line, head });
    ask.toggleAttribute("data-off", off);
    ask.style.setProperty("--more", `${more}px`);
    win.scrollTop = from;
    const shown = win.scrollTop + win.clientHeight;
    // The fade must not lie on the words one came for.
    const clear = !eye || eye.bottom <= shown - line + EDGE;
    ask.toggleAttribute("data-goes-on", clear && shown < full - EDGE);
    const names = [
      ...new Set(
        quotesIn(win)
          .filter((el) => isCutOff(win, el))
          .map((el) => el.dataset.v),
      ),
    ];
    if (label) {
      label.textContent = names.length
        ? `, with ${names.length > 1 ? "quotes" : "quote"} ${inWords(names)}`
        : "";
    }
  });
}
