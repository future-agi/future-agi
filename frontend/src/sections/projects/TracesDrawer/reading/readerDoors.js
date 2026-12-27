import { find } from "../reader/readerText";

// The sentence of a reading is the way into the conversation: every name and
// number in it that stands there, letter for letter, leads to its place, and
// a turn it names to that turn. What is underlined in the sentence is in the
// conversation, what is not the AI says by itself. A search for the same
// letters, nothing else: no place is guessed.

const MOST_DOORS = 5;
const LONGEST = 32;

const NUMBER = String.raw`(?<![\p{L}\p{N}.,])[$€£¥]?\d(?:[\d.,:/]*\d)?%?`;
const AND = String.raw`\s?(?:to|-|–|—|and)\s?`;
// What in a sentence can be looked up: a turn, words in quotation marks or
// backticks, names with the number after them (NetLogo Web, DALL-E, Table 14),
// a word only code has (get_user, createUser(), ChatGPT3.5), a range, a
// number.
const KINDS = [
  ["turn", /(?<![\p{L}\p{N}])[Tt]urn \d+/gu],
  [
    "said",
    /(?<![\p{L}\p{N}])(?:"([^"\n]+)"|“([^”\n]+)”|`([^`\n]+)`|'([^'\n]+)'|‘([^’\n]+)’)(?![\p{L}\p{N}])/gu,
  ],
  [
    "name",
    /(?<![\p{L}\p{N}_.])\p{Lu}[\p{L}\p{N}'’&-]*(?:\s+(?:\p{Lu}[\p{L}\p{N}'’&-]*|\d+(?![\p{L}\p{N}.,%])))*(?![\p{L}\p{N}_&]|[._][\p{L}\p{N}]|\(\))/gu,
  ],
  [
    "name",
    /(?<![\p{L}\p{N}_.])(?:\p{L}[\p{L}\p{N}]*(?:[_.][\p{L}\p{N}]+)+(?:\(\))?|\p{L}[\p{L}\p{N}_]*\(\)|\p{L}*\p{Ll}\p{Lu}[\p{L}\p{N}]*|\p{L}+\p{N}[\p{L}\p{N}]*)(?![\p{L}\p{N}])/gu,
  ],
  ["number", new RegExp(`${NUMBER}${AND}[$€£¥]?\\d(?:[\\d.,:/]*\\d)?%?`, "gu")],
  ["number", new RegExp(NUMBER, "gu")],
];

// Words every sentence of a reading has, and those that only begin one.
const COMMON =
  /^(The )?(Agents?|Users?|Assistant|AI|I|A|An|It|Its|He|She|They|This|That|These|Those|When|While|After|Before|But|And|Or|In|On|At|For|To|By|Of|As|If|No|Not|With|Yes|Turns?|English)( \d+)?$/;

const says = (words, kind) => {
  if (kind === "turn") return true;
  if (kind === "number") {
    return words.replace(/\D/g, "").length > 1 || /[$€£¥%]/.test(words);
  }
  return words.length > 1 && !COMMON.test(words);
};

// Where the whole does not stand in the conversation, a part of it may: each
// end of a range, a name without its number, the number alone.
function partsOf({ from, words, kind }) {
  const pattern =
    kind === "number" ? /[^\s–—-]*\d[^\s–—-]*/g : /^.*(?=\s\d+$)|\d+$/g;
  if (kind !== "number" && !/\s\d+$/.test(words)) return [];
  return [...words.matchAll(pattern)]
    .map((match) => ({
      from: from + match.index,
      to: from + match.index + match[0].length,
      words: match[0],
      kind: /\p{L}/u.test(match[0]) ? "name" : "number",
    }))
    .filter((part) => part.words !== words && says(part.words, part.kind));
}

/** The names and numbers of a sentence, in order: `[{from, to, words, kind,
 * parts}]`, none over another. */
export function namesIn(sentence) {
  const taken = [];
  const free = (from, to) => taken.every((o) => to <= o.from || from >= o.to);
  KINDS.forEach(([kind, pattern]) => {
    for (const match of sentence.matchAll(pattern)) {
      const inner = match.slice(1).find(Boolean);
      let words = inner ?? match[0];
      let from = match.index + (inner ? 1 : 0);
      if (kind === "name") {
        words = words.replace(/['’]s$|['’&-]+$/u, "");
        // The first word of a sentence is written large in any case.
        const opens = from === 0 || /[.!?]\s+$/.test(sentence.slice(0, from));
        const first = /^\S+/.exec(words)[0];
        if (opens && /^\p{Lu}\p{Ll}+$/u.test(first)) {
          const rest = words.slice(first.length);
          from += first.length + (rest.length - rest.trimStart().length);
          words = rest.trim();
        }
      }
      const name = { from, to: from + words.length, words, kind };
      const fits = words.length <= LONGEST && free(name.from, name.to);
      if (fits && says(words, kind)) {
        taken.push({ ...name, parts: partsOf(name) });
      }
    }
  });
  return taken.sort((p, q) => p.from - q.from);
}

const escaped = (text) => text.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");

/** Where a number stands in a text, `{a, b}` or null: with or without the
 * signs that part its thousands. 1,500 is 1500, but 1.50 is not 150 and 40 is
 * not in 1,405. */
export function numberIn(text, words) {
  const pattern = words
    .split(new RegExp(`(${AND})`))
    .map((part, k) => {
      if (k % 2) return AND;
      const [whole, ...rest] = part.split(/\.(?=\d+%?$)/);
      const loose = whole
        .replace(/,(?=\d{3})/g, "")
        .split(/(\d+)/)
        .map((piece) =>
          /^\d+$/.test(piece)
            ? piece.replace(/\B(?=(\d{3})+$)/g, "[,\\u00a0\\u202f ]?")
            : escaped(piece),
        )
        .join("");
      return [loose, ...rest.map(escaped)].join("\\.");
    })
    .join("");
  const match = new RegExp(
    `(?<![\\d.,:/])${pattern}(?![\\d%]|[.,:/]\\d)`,
    "u",
  ).exec(text);
  return match && { a: match.index, b: match.index + match[0].length };
}

// A name only a product or code has is the same in small letters, for that is
// how people type it (automatic1111); a plain word is not (Table, table).
const isOwn = (words) => /\d|\p{Lu}.*\p{Lu}/u.test(words) && words.length > 3;

const placeIn = (text, { words, kind }, small = false) => {
  if (kind === "number") return small ? null : numberIn(text, words);
  // A long conversation has a thousand texts: most need no closer look.
  const first = /^\S+/.exec(words)[0];
  const there = small
    ? isOwn(words) && text.toLowerCase().includes(first.toLowerCase())
    : text.includes(first);
  const at = there ? find(text, words) : null;
  return at?.whole && (small || at.exact) ? { a: at.a, b: at.b } : null;
};

/**
 * Where the names and numbers of the sentence lead: `[{from, to, id, msg,
 * q, v}]`, at most five, or `{from, to, n}` for a turn it names. `id` lights
 * both ends; a name inside a quote the reading gives takes the quote's letter
 * (`v`) for it. Of several places the reply that broke goes first, then the
 * turn it broke in, what stands before it, and what came after; of these a
 * quote, then the nearest. A word that
 * stands in most messages leads nowhere in particular, and is left alone.
 */
export function doorsOf(model) {
  const { msgs, broken, ev } = model;
  if (model.unread || !model.failed || !msgs.length) return [];
  const at = broken?.index ?? Infinity;
  const home = model.brokeAt;
  const rank = (message) => {
    if (message === broken) return 0;
    if (message.x === home) return 1;
    return message.index < at ? 2 : 3;
  };
  const near = (p, q) =>
    rank(p.msg) - rank(q.msg) ||
    Number(Boolean(q.held)) - Number(Boolean(p.held)) ||
    Math.abs(p.msg.index - at) - Math.abs(q.msg.index - at) ||
    q.msg.index - p.msg.index;
  // What the user asked for, where the page counted it, is marked like a
  // quote.
  const { counted } = model;
  const asked = counted && { n: counted.id, msg: counted.ask, q: counted.q };
  const quotes = [...ev, ...(asked ? [asked] : [])]
    .filter((v) => v.msg)
    .map((v) => ({ v, ...find(v.msg.text, v.q) }));
  // Where a message holds a name, and the quote it stands in there.
  const placesOf = (name, small) =>
    msgs
      .map((msg) => ({ msg, ...placeIn(msg.text, name, small) }))
      .filter((place) => place.b)
      .map(({ msg, a, b }) => {
        const inside = quotes.filter((o) => o.v.msg === msg);
        const held =
          inside.find((o) => o.a <= a && o.b >= b) ??
          inside.find((o) => placeIn(msg.text.slice(o.a, o.b), name, small));
        return { msg, a, b, held: held?.v ?? null };
      });
  const seen = new Set();
  const leads = (name) => {
    const { from, to, words, kind, parts = [] } = name;
    const key = words.toLowerCase();
    if (seen.has(key)) return [];
    seen.add(key);
    if (kind === "turn") {
      const no = Number(words.slice(5));
      const turn = model.turns.find((x) => x.no === no);
      return turn && model.turns.length > 1 ? [{ from, to, n: turn.n }] : [];
    }
    let places = placesOf(name);
    if (!places.length) places = placesOf(name, true);
    if (!places.length) return parts.flatMap(leads);
    if (msgs.length > 3 && places.length > msgs.length / 2) return [];
    const [{ msg, a, b, held }] = places.sort(near);
    return [{ from, to, msg, q: msg.text.slice(a, b), v: held }];
  };
  return namesIn(model.why)
    .flatMap(leads)
    .slice(0, MOST_DOORS)
    .map((door, k) => ({ ...door, id: door.v?.n ?? `d${k}` }));
}
