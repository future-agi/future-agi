import {
  classesOf,
  element,
  hasSimpleHtml,
  textOf,
  withoutSimpleHtml,
} from "src/sections/common/SafeMarkdown/markdownModel";
import {
  count,
  find,
  grouped,
  lengthOf,
  plain,
  sizeOf,
  widened,
} from "./readerText";
import { cap, inWords } from "./words";

// Marking and folding a message. Both work on a page's tree after it was
// sanitized, so a message can add nothing of its own to them. A mark is an
// underline over the words a quote was taken from, with the quote's letter
// after the last of them (`reader-letter`). A fold leaves the blocks in the
// tree, named with `dataHide`, and puts a button (`reader-fold`) before them.

/** The mark on what the user asked for, which has no letter of its own. */
export const ASKED = "asked";
export const LETTER = "reader-letter";
export const FOLD = "reader-fold";

// ---- What is read in a tree ----

const BREAKS = new Set(
  "p li tr td th pre blockquote br h1 h2 h3 h4 h5 h6".split(" "),
);

// All that can be read below `root` as one text, and which node each stretch
// of it comes from. The number of a list item is drawn by the browser: it
// counts as words with no node of its own. A new block is a new line.
function seen(root) {
  let s = "";
  const parts = [];
  const walk = (node, parent, row, number) => {
    if (node.type === "text") {
      parts.push({ at: s.length, node, parent, row });
      s += node.value;
      return;
    }
    if (node.type !== "element" && node.type !== "root") return;
    if (node.tagName === FOLD || node.tagName === LETTER) return;
    if (BREAKS.has(node.tagName)) s += "\n";
    if (node.tagName === "li" && parent?.tagName === "ol") s += `${number}. `;
    const inRow = node.tagName === "tr" ? node : row;
    let item = node.properties?.start ?? 1;
    node.children.forEach((child) => {
      walk(child, node, inRow, item);
      if (child.tagName === "li") item += 1;
    });
  };
  walk(root, null, null, 1);
  return { s, parts };
}

const text = (value) => ({ type: "text", value });

/** The marks of a text as stretches that don't overlap:
 * `[{from, to, mark, last}]`, `last` the quotes whose words end there. Where
 * two quotes share words, those of the reply that broke win. */
export function stretches(source, marks) {
  const ranges = marks
    .map((mark) => {
      let { q } = mark;
      let found = find(source, q);
      if (!found && hasSimpleHtml(q)) {
        // Its line breaks and bold words were drawn, not written.
        q = withoutSimpleHtml(q);
        found = find(source, q);
      }
      return found && { mark, ...widened(source, q, found) };
    })
    .filter(Boolean);
  const cuts = [...new Set(ranges.flatMap((r) => [r.a, r.b]))].sort(
    (p, q) => p - q,
  );
  const out = [];
  cuts.slice(0, -1).forEach((from, k) => {
    const to = cuts[k + 1];
    const over = ranges.filter((r) => r.a <= from && r.b >= to);
    if (!over.length) return;
    const top = over.find((r) => r.mark.red) || over[0];
    const ends = ranges.filter((r) => r.b === to).map((r) => r.mark);
    out.push({ from, to, mark: top.mark, last: ends });
  });
  return out;
}

/** The classes of a mark: red only in the reply that broke, and of a name the
 * sentence holds the thinnest line there is. */
export const markClass = (mark) => [
  "q",
  ...(mark.red ? ["red"] : []),
  ...(mark.door ? ["door"] : []),
];
/** The marks that carry a letter: every quote. A name of the sentence and what
 * the user asked for (`bare`) have none. */
export const lettered = (marks) =>
  marks.filter((one) => one.n && !one.door && !one.bare);

const markOf = (mark, children) =>
  element(
    "mark",
    {
      className: markClass(mark),
      dataV: mark.n ?? undefined,
    },
    children,
  );
const letterOf = (mark) =>
  element(LETTER, { dataV: mark.n, dataRed: mark.red ? "" : undefined });

const GLUED = 24;
// A letter never stands alone at the start of a line: it stays with the last
// word of its quote.
function withLetters(mark, words, ends) {
  const after = lettered(ends).map(letterOf);
  if (!after.length) return [markOf(mark, [text(words)])];
  const k = words.search(/\S+\s*$/);
  if (k <= 0 || words.length - k > GLUED) {
    return [markOf(mark, [text(words)]), ...after];
  }
  return [
    markOf(mark, [text(words.slice(0, k))]),
    element("span", { className: ["glue"] }, [
      markOf(mark, [text(words.slice(k))]),
      ...after,
    ]),
  ];
}

/** Marks the quotes in a tree, and the names the sentence leads to. A quote
 * in a table marks its whole row, with the letter in the row's first cell. */
export function markTree(tree, marks) {
  if (!marks.length) return;
  const { s, parts } = seen(tree);
  const found = stretches(s, marks);
  if (!found.length) return;
  const rows = new Map();
  parts.forEach(({ at, node, parent, row }) => {
    const end = at + node.value.length;
    const mine = found.filter((one) => one.from < end && one.to > at);
    if (!mine.length) return;
    const pieces = [];
    let done = 0;
    mine.forEach((one) => {
      let x = Math.max(one.from - at, 0);
      let y = Math.min(one.to - at, node.value.length);
      while (x < y && /\s/.test(node.value[x])) x += 1;
      while (y > x && /\s/.test(node.value[y - 1])) y -= 1;
      const ends = one.to <= end ? one.last : [];
      if (row && !one.mark.door) {
        if (x < y || ends.length) {
          const held = rows.get(row) || { mark: one.mark, ends: [] };
          held.ends.push(...ends);
          rows.set(row, held);
        }
        return;
      }
      if (x >= y) return;
      if (x > done) pieces.push(text(node.value.slice(done, x)));
      pieces.push(...withLetters(one.mark, node.value.slice(x, y), ends));
      done = y;
    });
    if (!pieces.length) return;
    // A line of code with marked words is read whole: it wraps where others
    // run on.
    if (classesOf(parent).includes("ln")) {
      parent.properties = { ...parent.properties, className: ["ln", "whole"] };
    }
    if (done < node.value.length) pieces.push(text(node.value.slice(done)));
    parent.children.splice(parent.children.indexOf(node), 1, ...pieces);
  });
  rows.forEach(({ mark, ends }, row) => {
    row.properties = {
      ...row.properties,
      className: markClass(mark),
      dataV: mark.n ?? undefined,
    };
    const cell = row.children.find((one) => /^t[dh]$/.test(one.tagName));
    const after = lettered(ends).map(letterOf);
    if (!cell || !after.length) return;
    if (textOf(cell).length < GLUED) {
      cell.properties = { ...cell.properties, className: ["glue"] };
    }
    cell.children.push(...after);
  });
}

// ---- Folding a long reply ----
// It keeps the words the reading quotes, what stands around them, and its
// end; each stretch without any folds to one line that names what it holds.
// Without a quote nobody knows which words to keep, so it folds much later.
// The same at every width: folding sooner on a phone would hide the very
// items the claim names.

const LONG = 1500;
const ROOM = 950;
const BLIND = 3200;
const GLANCE = 700;
const CRUMB = 360;
// About eleven lines: more than that before the first quoted words is far.
const ABOVE = 720;
const AROUND = 6;
const WINDOW = 24;
const FIRST_LINES = 12;

const isElement = (node) => node.type === "element";
const isMark = (node) =>
  isElement(node) && classesOf(node).includes("q") && node.tagName !== "span";
const holds = (node, is) =>
  is(node) || (node.children ?? []).some((child) => holds(child, is));
const all = (node, is) => [
  ...(is(node) ? [node] : []),
  ...(node.children ?? []).flatMap((child) => all(child, is)),
];
const hide = (node, key) => {
  node.properties = { ...node.properties, dataHide: key };
};
const button = (key, label, properties) =>
  element(FOLD, { dataKey: key, dataLabel: label, ...properties });

const KINDS = { pre: "code", table: "table" };
const NAMES = {
  item: ["list item"],
  paragraph: ["paragraph"],
  code: ["piece of code", "pieces of code"],
  table: ["table"],
};

// The blocks of a reply, each item of its lists on its own.
function unitsOf(tree) {
  return tree.children.filter(isElement).flatMap((el) => {
    if (!/^[ou]l$/.test(el.tagName)) {
      return [{ el, parent: tree, kind: KINDS[el.tagName] || "paragraph" }];
    }
    const items = el.children.filter((one) => one.tagName === "li");
    const start = el.properties?.start ?? 1;
    return items.map((item, k) => {
      const number = el.tagName === "ol" ? start + k : null;
      // An item keeps its number when those before it are folded.
      if (number !== null)
        item.properties = { ...item.properties, value: number };
      return { el: item, parent: el, kind: "item", list: el, number };
    });
  });
}

// Hides s[from, to) of a block, a word at its edges whole, and puts a button
// that names it before it.
function tuck(el, start, stop, { key, open, label }) {
  if (open.has(key)) return true;
  const { s, parts } = seen(el);
  let from = start;
  let to = stop;
  while (from > 0 && from < to && /\S/.test(s[from - 1])) from += 1;
  while (to > from && to < s.length && /\S/.test(s[to])) to -= 1;
  let first = true;
  parts.forEach(({ at, node, parent }) => {
    const x = Math.max(from - at, 0);
    const y = Math.min(to - at, node.value.length);
    if (x >= y || isMark(parent)) return;
    const pieces = [
      ...(x > 0 ? [text(node.value.slice(0, x))] : []),
      ...(first ? [button(key, label(s.slice(from, to)), { dataIn: "" })] : []),
      element("span", { className: ["tucked"], dataHide: key }, [
        text(node.value.slice(x, y)),
      ]),
      ...(y < node.value.length ? [text(node.value.slice(y))] : []),
    ];
    first = false;
    parent.children.splice(parent.children.indexOf(node), 1, ...pieces);
  });
  return !first;
}

// One very long paragraph: what stands around its quotes, or its beginning.
function tuckParagraph(unit, k, open) {
  const { s, parts } = seen(unit.el);
  const quotes = parts.filter((part) => isMark(part.parent));
  const from = quotes.length ? quotes[0].at : 0;
  const to = quotes.length
    ? quotes.at(-1).at + quotes.at(-1).node.value.length
    : 800;
  const after =
    s.length - (to + 300) > CRUMB &&
    tuck(unit.el, to + 300, s.length, {
      key: `after${k}`,
      open,
      label: (value) => `${lengthOf(value)} more`,
    });
  const before =
    from - 300 > CRUMB &&
    tuck(unit.el, 0, from - 300, {
      key: `before${k}`,
      open,
      label: (value) => `${lengthOf(value)} before`,
    });
  return after || before;
}

// A long piece of code shows its first lines. Where the reading quotes it or
// the user named a line, the lines around that.
function windowCode(pre, k, { open, named }) {
  const code = pre.children.find((one) => one.tagName === "code");
  const lines = code?.children ?? [];
  const n = lines.length;
  if (n <= WINDOW) return;
  const eye = new Set(named.map((line) => line - 1));
  lines.forEach((line, at) => {
    if (holds(line, isMark)) eye.add(at);
  });
  named.forEach((line) => {
    lines[line - 1].properties.className = ["ln", "named"];
  });
  if (named.length) {
    pre.properties.dataNote = `, ${named.length > 1 ? "lines" : "line"} ${inWords(named.map(String))} named by the user`;
  }
  const see = new Set();
  const first = eye.size ? 3 : FIRST_LINES;
  for (let at = 0; at < first; at += 1) see.add(at);
  eye.forEach((at) => {
    for (let d = -AROUND; d <= AROUND; d += 1) see.add(at + d);
  });
  const out = [];
  for (let a = 0; a < n; a += 1) {
    if (see.has(a)) out.push(lines[a]);
    else {
      let b = a;
      while (b + 1 < n && !see.has(b + 1)) b += 1;
      const run = lines.slice(a, b + 1);
      const key = `code${k}-${a}`;
      if (run.length < 4 || open.has(key)) out.push(...run);
      else {
        const label = `Lines ${grouped(a + 1)} to ${grouped(b + 1)}`;
        out.push(
          button(key, label, { dataIn: "code" }),
          element("span", { className: ["seg"], dataHide: key }, run),
        );
      }
      a = b;
    }
  }
  code.children = out;
}

// What a run of folded blocks is called: "Items 4 to 58", "2 paragraphs and
// 1 table".
function runName(run) {
  const numbered = run.every((u) => u.number && u.list === run[0].list);
  if (numbered && run.length > 1) {
    return `Items ${run[0].number} to ${run.at(-1).number}`;
  }
  const kinds = {};
  run.forEach((u) => {
    kinds[u.kind] = (kinds[u.kind] || 0) + 1;
  });
  return cap(
    inWords(Object.entries(kinds).map(([kind, n]) => count(n, ...NAMES[kind]))),
  );
}

/**
 * Folds a reply's tree: `named` gives the lines of a piece of code the user
 * named (from its lines), `glance` keeps only as much as one glance needs,
 * `open` holds the keys of what was unfolded. Returns how many folds the
 * reply has, opened ones too.
 */
export function foldTree(tree, { open, named, glance = false }) {
  const pieces = all(tree, (node) => node.tagName === "pre");
  pieces.forEach((pre, k) => {
    const lines = textOf(pre).split("\n");
    windowCode(pre, k, {
      open,
      named: pieces.length === 1 ? named(lines) : [],
    });
  });
  const units = unitsOf(tree);
  units.forEach((u, k) => {
    u.has = holds(u.el, isMark);
    const own = sizeOf(textOf(u.el));
    const plain =
      u.kind !== "code" &&
      u.kind !== "table" &&
      !holds(u.el, (node) => node.tagName in KINDS);
    u.length = own;
    if (u.kind !== "code" && u.kind !== "table") {
      // In characters, but a line is a line: 35 names of one word each are
      // as long as 35 sentences.
      const inside = u.el.children.flatMap((child) =>
        all(child, (node) => /^(li|p|br)$/.test(node.tagName)),
      );
      u.length = Math.max(own, 60 * Math.max(1, inside.length));
    }
    if (plain && own > LONG && tuckParagraph(u, k, open)) {
      u.tucked = true;
      u.length = 900;
    }
    if (u.kind === "code") u.size = Math.min(420, u.length);
    else if (u.kind === "table") u.size = Math.min(500, u.length + 60);
    else u.size = u.length + 40;
  });
  let made = units.some((u) => u.tucked) ? 1 : 0;
  const blind = !units.some((u) => u.has);
  const full = blind ? (glance ? GLANCE : BLIND) : LONG;
  const total = units.reduce(
    (sum, u) => sum + (u.kind === "code" ? u.size : u.length),
    0,
  );
  // The first quoted words are what one came for: what stands before them and
  // would push them far down folds, also in a reply that is not long.
  const at = units.findIndex((u) => u.has);
  const above = units
    .slice(0, Math.max(0, at))
    .reduce((sum, u) => sum + u.size, 0);
  const short = total <= full;
  if (short && above <= ABOVE) return made;

  let room = blind ? full * 0.7 : ROOM;
  let upward = above > ABOVE ? ABOVE / 2 : Infinity;
  const keep = (u) => {
    if (!u || u.keep) return;
    u.keep = true;
    room -= u.size;
  };
  if (short) units.slice(at).forEach(keep);
  // The line that leads to them stays.
  if (above > ABOVE && units[at - 1].size <= 200) keep(units[at - 1]);
  keep(units[0]);
  units.filter((u) => u.has).forEach(keep);
  if (units.at(-1).length < 700) keep(units.at(-1));
  if (upward === Infinity) keep(units.find((u) => u.kind === "code"));
  const eyes = units.map((u, k) => (u.has ? k : -1)).filter((k) => k >= 0);
  if (!eyes.length) eyes.push(0);
  for (let d = 1; d < units.length && room > 0; d += 1) {
    eyes.forEach((k) => {
      [k + d, k - d].forEach((n) => {
        const u = units[n];
        if (!u || u.keep || room < u.size) return;
        if (n < at) {
          if (upward < u.size) return;
          upward -= u.size;
        }
        keep(u);
      });
    });
  }
  for (let a = 0; a < units.length; a += 1) {
    if (units[a].keep) continue;
    let b = a;
    while (b + 1 < units.length && !units[b + 1].keep) b += 1;
    const run = units.slice(a, b + 1);
    if (run.reduce((sum, u) => sum + u.length, 0) >= CRUMB) {
      const key = `blocks${a}`;
      made += 1;
      if (!open.has(key)) {
        const { el, parent, list } = run[0];
        const inside = list && list.children.find(isElement) !== el;
        const label = button(key, runName(run), {
          dataIn: inside ? "list" : undefined,
        });
        const before = inside || !list ? el : list;
        const into = inside || !list ? parent : tree;
        into.children.splice(into.children.indexOf(before), 0, label);
        run.forEach((u) => hide(u.el, key));
        new Set(run.map((u) => u.list).filter(Boolean)).forEach((one) => {
          const items = one.children.filter((item) => item.tagName === "li");
          if (items.every((item) => item.properties.dataHide)) hide(one, key);
        });
      }
    }
    a = b;
  }
  return made;
}

// ---- What is searched for ----

/** What a match carries, in a tree or in plain text. */
export const hitProps = (index, current) => ({
  "data-testid": "session-search-match",
  "data-match-index": index,
  "data-active": index === current ? "true" : "false",
});

/**
 * Marks where `query` stands in a tree as it reads, across code, bold and
 * links. `indexes` are the numbers of this message's matches, in their order.
 * Returns how many places it marked: words that stand only in the source, as
 * a typed backquote does, are in none.
 */
export function hitTree(tree, { query, indexes, current }) {
  const word = query.trim();
  if (!word) return 0;
  const { s, parts } = seen(tree);
  const pattern = new RegExp(
    word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s+"),
    "giu",
  );
  const hits = [...s.matchAll(pattern)]
    .slice(0, indexes.length)
    .map((match, k) => ({
      from: match.index,
      to: match.index + match[0].length,
      props: hitProps(indexes[k], current),
    }));
  if (!hits.length) return 0;
  parts.forEach(({ at, node, parent }) => {
    const mine = hits.filter(
      (one) => one.from < at + node.value.length && one.to > at,
    );
    if (!mine.length) return;
    const pieces = [];
    let done = 0;
    mine.forEach(({ from, to, props }) => {
      const x = Math.max(from - at, 0);
      const y = Math.min(to - at, node.value.length);
      if (x > done) pieces.push(text(node.value.slice(done, x)));
      pieces.push(
        element("mark", { className: ["hit"], ...props }, [
          text(node.value.slice(x, y)),
        ]),
      );
      done = y;
    });
    if (done < node.value.length) pieces.push(text(node.value.slice(done)));
    parent.children.splice(parent.children.indexOf(node), 1, ...pieces);
  });
  return hits.length;
}

/**
 * The rehype plugin of one reply. `onDrawn` is told how many folds it has and
 * how many of `hits` it shows; `whole` leaves everything open, and so does a
 * reply in which what is searched for was found. `blind`: what is marked does
 * not count for what folds.
 */
export const rehypeReader =
  ({ marks, whole = false, blind = false, hits = null, onDrawn, ...folding }) =>
  () =>
  (tree) => {
    if (!blind) markTree(tree, marks);
    const drawn = hits ? hitTree(tree, hits) : 0;
    const folds = whole || drawn ? 0 : foldTree(tree, folding);
    if (blind) markTree(tree, marks);
    onDrawn?.({ folds, hits: drawn });
  };

// ---- The words of a folded reply ----

const BEFORE = 36;
const LINE = 420;
/** The one line of a folded message: where it holds a name or a number of
 * the sentence the words around that, else its first ones. */
export function lineOf(source, marks) {
  const flat = plain(source);
  const found = marks
    .filter((mark) => mark.door)
    .map((mark) => find(flat, mark.q)?.a)
    .filter((at) => at !== undefined);
  let from = Math.max(0, Math.min(Infinity, ...found) - BEFORE);
  if (!found.length || !from) return flat.slice(0, LINE);
  while (/\S/.test(flat[from - 1])) from += 1;
  return `… ${flat.slice(from, from + LINE)}`;
}

/**
 * The passages of a reply the reading quotes, each with what stands around
 * it: `[text]`.
 */
export function passages(source, marks) {
  const places = marks
    .map((mark) => find(source, mark.q))
    .filter(Boolean)
    .sort((p, q) => p.a - q.a);
  const out = [];
  let done = -1;
  places.forEach(({ a, b }) => {
    if (b <= done) return;
    let from = Math.max(source.lastIndexOf("\n", a) + 1, a - 90, done);
    let to = source.indexOf("\n", b);
    if (to < 0) to = source.length;
    while (from > 0 && from < a && /\S/.test(source[from - 1])) from += 1;
    if (to - b > 140) {
      to = b + 140;
      for (let k = 0; k < 20 && /\S/.test(source[to] ?? " "); k += 1) to += 1;
    }
    done = to;
    const words = source.slice(from, to).replace(/\*\*|`|^\|\s*/g, "");
    out.push(
      `${from > 0 ? "… " : ""}${words}${to < source.length ? " …" : ""}`,
    );
  });
  return out;
}
