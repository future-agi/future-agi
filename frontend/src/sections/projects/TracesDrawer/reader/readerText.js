// The conversation reader's rules about words, with no React and no page:
// where a quote stands in a text, what two replies have in common, and how a
// text is measured, named and shortened. Everything here only counts and
// compares; nothing guesses what a text means.

// ---- Letters, length and direction ----

const RTL = /[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]/;

/** Which way a text runs, by its first letter: "rtl", "ltr" or null. */
export function dirOf(text) {
  const letter = /\p{L}/u.exec(text)?.[0];
  if (!letter) return null;
  return RTL.test(letter) ? "rtl" : "ltr";
}

const WIDER =
  /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\u3000-\u303f\uff00-\uff60]/gu;

/** A text's length in the room it takes: Chinese, Japanese and Korean
 * letters are about twice as wide, so they count twice. */
export const sizeOf = (text) => text.length + (text.match(WIDER) || []).length;

const WORDY = /[\p{L}\p{N}\p{M}]/u;

/** A text's letters and digits in lower case, with the place of each. */
export function letters(text) {
  let s = "";
  const map = [];
  for (let i = 0; i < text.length; ) {
    const c = String.fromCodePoint(text.codePointAt(i));
    if (WORDY.test(c)) {
      for (const l of c.toLowerCase()) {
        s += l;
        for (let k = 0; k < l.length; k += 1) map.push(i);
      }
    }
    i += c.length;
  }
  return { s, map };
}

/** Whether `text` holds the letters of `part`, whatever stands between. */
export function within(text, part) {
  const p = letters(part).s;
  return p.length > 1 && letters(text).s.includes(p);
}

/** Whether two sentences say the same, or one stands in the other. */
export function same(a, b) {
  const p = letters(a || "").s;
  const q = letters(b || "").s;
  if (!p || !q) return false;
  if (p === q) return true;
  return p.length > 12 && q.length > 12 && (p.includes(q) || q.includes(p));
}

/** A quote on one line, a table's row as a list. */
export const tidy = (quote) =>
  quote
    .replace(/^\|\s*|\s*\|$/g, "")
    .replace(/\s*\|\s*/g, ", ")
    .replace(/\s+/g, " ")
    .trim();

/** A message on one line, without its code and its Markdown signs. */
export const plain = (text) =>
  String(text || "")
    .replace(/```[\s\S]*?(```|$)/g, " ")
    .replace(/\*\*|__|`|^#+\s/gm, "")
    .replace(/\s+/g, " ")
    .trim();

const TIED = 24;
/** A text in two, so that what follows its end never stands alone on the next
 * line: `[before, end]`, the end its last words, of one very long word the
 * last few letters. */
export function tied(text, most = 2) {
  const starts = [...text.matchAll(/\S+/g)].map((word) => word.index);
  for (let n = Math.min(most, starts.length); n > 0; n -= 1) {
    const at = starts.at(-n);
    if (text.length - at <= TIED) return [text.slice(0, at), text.slice(at)];
  }
  const end = [...text].slice(-6).join("");
  return [text.slice(0, text.length - end.length), end];
}

// ---- Finding a quote ----
// First sign for sign: only spaces, line breaks and signs that are Markdown
// where they stand may differ. If no place has that, letter for letter, but
// then the signs that change a meaning must be the same: x -= 1 is not
// x += 1, and 1.50 is not 150.

const SIGNS =
  /[-+*/%&^<>=!]=|=>|->|(?<=\d)[.,](?=\d)|(?<![\p{L}\p{N})\]])[-+](?=\d)|(?<=[\p{L}\p{N})\]]\s?)[+/=<>](?=\s?[\p{L}\p{N}(])|(?<=[\p{L}\p{N})\]])\*{1,2}(?=[\p{L}\p{N}(])|(?<=[\p{L}\p{N})\]] )\*{1,2}(?= [\p{L}\p{N}(])|(?<=[\p{L}\p{N}])_(?=[\p{L}\p{N}])|%/gu;
const signs = (text) => (text.match(SIGNS) || []).join(" ");
// Scripts that set no space between two words.
const JOINED =
  /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Thai}]/u;

// Whether s[a, b) begins and ends where a word does.
function apart(s, a, b) {
  const cut = (x, y) =>
    Boolean(x && y) &&
    ((WORDY.test(x) && WORDY.test(y) && !JOINED.test(x) && !JOINED.test(y)) ||
      (/[-+]/.test(x) && /\d/.test(y)));
  return !cut(s[a - 1], s[a]) && !cut(s[b - 1], s[b]);
}

// Which signs of `t` are Markdown and which mean themselves: stars,
// underscores and waves in pairs at the edge of a word, a hash or an arrow at
// the start of a line, the bars of a table, a backtick. a >= b, 2**3,
// get_user and a || b keep theirs. A quote may have lost its other half, and
// its line breaks.
function formal(t, quote) {
  const off = new Uint8Array(t.length);
  const put = (a, n) => off.fill(1, a, a + n);
  const word = (c) => Boolean(c) && WORDY.test(c) && !JOINED.test(c);
  const gap = (c) => !c || /\s/.test(c);
  for (const m of t.matchAll(/`+/g)) put(m.index, m[0].length);
  const open = { "*": [], _: [], "~": [] };
  for (const m of t.matchAll(/\*+|_+|~{2,}/g)) {
    const a = m.index;
    const n = m[0].length;
    const before = t[a - 1];
    const after = t[a + n];
    const opens = !gap(after) && !word(before);
    const closes = !gap(before) && !word(after);
    const list = open[m[0][0]];
    if (closes && list.length && a - list.at(-1)[0] < 2000) {
      put(...list.pop());
      put(a, n);
    } else if (opens) list.push([a, n]);
    else if (closes && quote) put(a, n);
  }
  if (quote) {
    for (const list of Object.values(open)) for (const o of list) put(...o);
  }
  const starts = quote
    ? /^\s*(#{1,6}|>|[*-])(?=\s)|(?<=\s)#{2,6}(?=\s)/g
    : /^[ \t]*(#{1,6}|>[ \t>]*|[*-])(?=\s)/gm;
  for (const m of t.matchAll(starts)) put(m.index, m[0].length);
  for (const m of t.matchAll(/^.*\|.*$/gm)) {
    const bars = [...m[0].matchAll(/(?<!\|)\|(?!\|)/g)];
    if (bars.length > 1 || /^\s*\||\|\s*$/.test(m[0])) {
      for (const b of bars) put(m.index + b.index, 1);
    }
  }
  return off;
}

// The three forms a quote is looked for in: as it stands, without its
// Markdown signs, and that without any space.
const form = (keepSigns, oneSpace) => (text, quote) => {
  const off = keepSigns ? null : formal(text, quote);
  const map = [];
  let s = "";
  let was = false;
  for (let i = 0; i < text.length; i += 1) {
    if (off?.[i]) continue;
    const gap = /\s/.test(text[i]);
    if (gap && (was || !oneSpace)) continue;
    was = gap;
    s += gap ? " " : text[i];
    map.push(i);
  }
  return { s, map };
};
const FORMS = [form(true, true), form(false, true), form(false, false)];

// A text is asked for several quotes: its forms are made once.
const made = new Map();
function once(make, text) {
  let forms = made.get(text);
  if (!forms) {
    if (made.size > 60) made.clear();
    forms = new Map();
    made.set(text, forms);
  }
  if (!forms.has(make)) forms.set(make, make(text));
  return forms.get(make);
}

const PLACES = 400;
function places(text, form1, wanted) {
  const out = [];
  let k = wanted ? form1.s.indexOf(wanted) : -1;
  while (k >= 0 && out.length < PLACES) {
    const end = form1.map[k + wanted.length - 1];
    const last = String.fromCodePoint(text.codePointAt(end));
    out.push([form1.map[k], end + last.length]);
    k = form1.s.indexOf(wanted, k + 1);
  }
  return out;
}

// What redaction left in a quote for a value it replaced
// ("<EMAIL_ADDRESS>"), also where the quote was cut inside it. The text shown
// holds the value itself, so any words may stand there.
const REPLACED = /<[A-Z_]+(?:>|$)/;
const REPLACED_CHARS = 200;
function findAround(text, quote) {
  const shown = once(FORMS[0], text);
  // Each part stands there as whole words ("Hi" is not in "History"), but for
  // an end that touches what was replaced ("ref<NUMBER>").
  const parts = quote
    .split(REPLACED)
    .map((part, k, all) => ({
      s: part.replace(/\s+/g, " ").trim(),
      from: k > 0 && WORDY.test(part[0] ?? ""),
      to: k < all.length - 1 && WORDY.test(part.at(-1) ?? ""),
    }))
    .filter(({ s }) => WORDY.test(s));
  if (!parts.length) return null;
  const next = ({ s, from, to }, start) => {
    let at = shown.s.indexOf(s, start);
    const isWhole = () => {
      const a = shown.map[at];
      const b = shown.map[at + s.length - 1] + 1;
      return (from || apart(text, a, a)) && (to || apart(text, b, b));
    };
    while (at >= 0 && !isWhole()) at = shown.s.indexOf(s, at + 1);
    return at;
  };
  for (
    let first = next(parts[0], 0);
    first >= 0;
    first = next(parts[0], first + 1)
  ) {
    let end = first + parts[0].s.length;
    const all = parts.slice(1).every((part) => {
      const at = next(part, end);
      if (at < 0 || at - end > REPLACED_CHARS) return false;
      end = at + part.s.length;
      return true;
    });
    if (all) {
      const b = shown.map[end - 1] + 1;
      return { a: shown.map[first], b, exact: true, whole: true };
    }
  }
  return null;
}

/**
 * Where a quote stands in a text: `{a, b, exact, whole}` or null. `exact` is
 * false when only its letters and the signs that change a meaning are there;
 * `whole` says that it begins and ends at a word. Of several places the first
 * that does so counts.
 */
export function find(text, quote) {
  const lettered = letters(quote).s;
  if (lettered.length < 2) return null;
  // However it is written, its letters stand there one after the other: a
  // text without them needs no closer look. A long conversation has a
  // thousand texts to look at for every quote.
  if (!once(letters, text).s.includes(lettered)) {
    return REPLACED.test(quote) ? findAround(text, quote) : null;
  }
  // One word is not found across the gap between two others ("no" in "on
  // occasion").
  const lone = !/\s/.test(quote.trim());
  const best = (all) => {
    const list = lone
      ? all.filter(([a, b]) => !/\s/.test(text.slice(a, b)))
      : all;
    return list.find(([a, b]) => apart(text, a, b)) || list[0];
  };
  const as = ([a, b], exact) => ({ a, b, exact, whole: apart(text, a, b) });
  for (const make of FORMS) {
    const at = best(places(text, once(make, text), make(quote, true).s.trim()));
    if (at) return as(at, true);
  }
  if (REPLACED.test(quote)) return findAround(text, quote);
  const mean = signs(quote.trim());
  const near = best(
    places(text, once(letters, text), lettered).filter(([from, b]) => {
      let a = from;
      while (a > 0 && /[-+]/.test(text[a - 1])) a -= 1;
      return (
        signs(text.slice(a, b + 1)) === mean || signs(text.slice(a, b)) === mean
      );
    }),
  );
  return near ? as(near, false) : null;
}

/** The end marks a quote found by its letters alone still has beside it. */
export function widened(text, quote, found) {
  let { a, b } = found;
  if (found.exact) return { a, b };
  const clean = quote.trim();
  const tail = /[^\p{L}\p{N}\p{M}\s|*_`]+$/u.exec(clean)?.[0] || "";
  const lead = /^[^\p{L}\p{N}\p{M}\s|*_`#>-]+/u.exec(clean)?.[0] || "";
  if (tail && text.startsWith(tail, b)) b += tail.length;
  if (lead && text.slice(a - lead.length, a) === lead) a -= lead.length;
  return { a, b };
}

// ---- What a later message repeats ----

const LEAST = 40;
const REPEATED_FROM = 2000;
const pieces = (text) => {
  const t = letters(text);
  const at = new Map();
  for (let k = t.s.length - LEAST; k >= 0; k -= 1) {
    at.set(t.s.slice(k, k + LEAST), k);
  }
  return { ...t, at };
};

/**
 * The longest run of 40 letters or more that stands in both texts, as it is
 * written in the first: `{n, q}` or null. Only the first 2,000 characters of
 * the other are looked at, each piece once.
 */
export function shared(text, other) {
  const o = letters(other.slice(0, REPEATED_FROM)).s;
  if (o.length < LEAST) return null;
  const t = once(pieces, text);
  let best = null;
  for (let i = 0; i + LEAST <= o.length; i += 1) {
    const at = t.at.get(o.slice(i, i + LEAST));
    if (at !== undefined) {
      let n = LEAST;
      while (i + n < o.length && o[i + n] === t.s[at + n]) n += 1;
      if (!best || n > best.n) {
        best = { n, q: text.slice(t.map[at], t.map[at + n - 1] + 1) };
      }
      i += n - LEAST;
    }
  }
  return best;
}

// ---- Comparing a reply with the agent's earlier ones ----

const linesOf = (text) =>
  text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);

// What stands between two fences of three backticks, the rest of the line of
// the first one left out. One way through the text, however many backticks
// stand in it.
function fenced(text) {
  const out = [];
  let from = 0;
  for (;;) {
    const open = text.indexOf("```", from);
    const line = open < 0 ? -1 : text.indexOf("\n", open + 3);
    const close = line < 0 ? -1 : text.indexOf("```", line + 1);
    if (close < 0) return out;
    out.push(text.slice(line + 1, close));
    from = close + 3;
  }
}

// Code is compared as it stands. Only what nobody sees may differ, spaces at
// the end of a line and the kind of line end: indentation and empty lines are
// part of what code says.
const codeOf = (text) =>
  fenced(text.replace(/\r/g, "")).flatMap((code) =>
    code
      .replace(/\n[ \t]*$/, "")
      .split("\n")
      .map((line) => line.trimEnd()),
  );
/** The lines of code a message holds. */
export const codeLines = (text) => once(codeOf, text);

const standing = (text) =>
  text
    .replace(/\r/g, "")
    .split("\n")
    .map((line) => line.trimEnd())
    .filter(Boolean);
// Lines that say something: brackets alone do not make two replies alike.
const worded = (list) =>
  list.filter((line) => letters(line).s.length >= 3).length;

const RANK = { reply: 5, code: 4, indent: 3, all: 2, part: 1 };
const SAME_REPLY_CHARS = 40;
const SAME_CODE_CHARS = 200;
const FEWEST_LINES = 5;
const MOST_LINES = 0.8;

/**
 * What a reply brings back of the agent's earlier ones (`[{n, text}]`):
 * `{of, kind, n, m}` or null, only in clear cases. `kind`: "reply" (word for
 * word), "code" (all n lines are the same), "indent" (n lines that differ in
 * nothing but the indentation of m of them), "all" (all n lines of the
 * earlier reply are back) or "part" (n of its m lines were there before).
 */
export function repeats(text, earlier) {
  let best = null;
  const better = (r) => {
    const more =
      !best ||
      RANK[r.kind] > RANK[best.kind] ||
      (r.kind === "part" && best.kind === "part" && r.n > best.n);
    if (more) best = r;
  };
  const mine = codeLines(text);
  const long = mine.join("\n").length > SAME_CODE_CHARS;
  const whole = text.trim();
  for (const e of earlier) {
    if (whole.length >= SAME_REPLY_CHARS && whole === e.text.trim()) {
      better({ of: e.n, kind: "reply" });
      continue;
    }
    const old = codeLines(e.text);
    if (
      long &&
      mine.length === old.length &&
      mine.every((line, k) => line.trimStart() === old[k].trimStart())
    ) {
      const moved = mine.filter((line, k) => line !== old[k]).length;
      better(
        moved
          ? { of: e.n, kind: "indent", n: mine.length, m: moved }
          : { of: e.n, kind: "code", n: mine.length },
      );
      continue;
    }
    // Prose may be indented differently; a reply that holds code may not.
    const by = mine.length || old.length ? standing : linesOf;
    const own = once(by, text);
    const theirs = once(by, e.text);
    const ownSet = new Set(own);
    const theirSet = new Set(theirs);
    const again = own.filter((line) => theirSet.has(line));
    const back = theirs.filter((line) => ownSet.has(line)).length;
    if (theirs.length >= FEWEST_LINES && back === theirs.length) {
      better({ of: e.n, kind: "all", n: theirs.length });
    } else if (
      own.length >= FEWEST_LINES &&
      again.length / own.length >= MOST_LINES &&
      worded(again) >= MOST_LINES * worded(own)
    ) {
      better({ of: e.n, kind: "part", n: again.length, m: own.length });
    }
  }
  return best;
}

// ---- What a text is, in a word or two ----

/** 1,204 as people write it. */
export const grouped = (n) => Number(n).toLocaleString("en-US");

/** "1 turn", "1,204 turns". */
export const count = (n, one, many = `${one}s`) =>
  `${grouped(n)} ${n === 1 ? one : many}`;

const segmenter =
  typeof Intl !== "undefined" && Intl.Segmenter
    ? new Intl.Segmenter(undefined, { granularity: "word" })
    : null;

/** How many words a text has, also where no space parts them. */
export function wordsIn(text) {
  if (!segmenter || text.length > 20000) {
    return text.split(/\s+/).filter(Boolean).length;
  }
  let n = 0;
  for (const part of segmenter.segment(text)) if (part.isWordLike) n += 1;
  return n;
}

/** How many characters a text has. Whoever counts them in Chinese or Japanese
 * counts no spaces. */
export const charactersIn = (text) =>
  isCounted(text) ? text.replace(/\s/g, "").length : text.trim().length;

const SIGNS_ALONE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/gu;
/** Whether a text is counted in characters: mostly Chinese or Japanese. */
const isCounted = (text) =>
  (text.match(SIGNS_ALONE) || []).length > text.length / 4;

/** How long a text is, as its readers count: "132 words", "675 characters". */
export const lengthOf = (text) =>
  isCounted(text)
    ? count(charactersIn(text), "character")
    : count(wordsIn(text), "word");

/** A line of a list: its indent, its mark and its words. */
export const ITEM = /^(\s*)([-*+•]|\d{1,4}[.)])\s+(.*)$/;

/** What a reply is: its code, its table, its list, else how long it is. */
export function shapeOf(text) {
  const all = linesOf(text);
  const code = codeLines(text).length;
  if (code >= 4) return `${grouped(code)} lines of code`;
  const rows = all.filter((line) => line.startsWith("|")).length;
  if (rows >= 4) return `table of ${rows - 2} rows`;
  const items = all.filter((line) => ITEM.test(line)).length;
  if (items >= 3) return `list of ${items}`;
  return lengthOf(text);
}

/** How many lines with words a text has. */
export const lineCount = (text) => linesOf(text).length;

/** A reply that is one piece of JSON, set out; null for any other. */
export function asJson(text) {
  if (!/^\s*[[{]/.test(text)) return null;
  try {
    const value = JSON.parse(text);
    return typeof value === "object" && value
      ? JSON.stringify(value, null, 2)
      : null;
  } catch {
    return null;
  }
}
