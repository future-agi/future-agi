import {
  codeLines,
  count,
  find,
  letters,
  lineCount,
  plain,
  repeats,
  sizeOf,
  within,
} from "./readerText";
import { clock, dateOf, inWords } from "./words";

// The turns of a conversation as the screen shows them: what each is called
// in the list, what a reply brings back of an earlier one, which part of a
// message is code, what folds. It knows the words alone. What somebody or
// something says of them is laid over them (TurnOver in screenTypes).

// ---- The turns ----

// What a turn is known by in the list: the user's words, else what stands
// first in it. One that begins like an earlier turn (the same task pasted
// again) begins where it differs from it.
const ALIKE = 24;
function nameOf(words, heads) {
  const head = words.slice(0, ALIKE);
  const earlier = heads.get(head) ?? [];
  let from = 0;
  // One that says the very same again has nothing to begin with.
  if (!earlier.includes(words)) {
    earlier.forEach((other) => {
      let k = 0;
      while (k < words.length && words[k] === other[k]) k += 1;
      if (k < words.length) from = Math.max(from, k);
    });
  }
  while (from > 0 && /\S/.test(words[from - 1])) from -= 1;
  if (head.length === ALIKE) heads.set(head, [...earlier, words]);
  return `${from ? "… " : ""}${words.slice(from)}` || "No words";
}

const isSame = (a, b) =>
  a.exchange === b.exchange &&
  a.says === b.says &&
  a.lone === b.lone &&
  a.runs === b.runs &&
  a.earlier === b.earlier &&
  Number(a.before) === Number(b.before);

/**
 * The turns of `exchanges` (screenTypes) with what each needs of the others:
 * `{turns, of, at(index), agents, codes()}`. A turn is `{n, index, exchange,
 * at, before, first, says, lone, runs, earlier}`: `n` its number, `before`
 * when the one right before it began, `runs` whether its trace begins with it
 * (a recorded call is one trace of many turns). `was` is what this gave
 * before: a turn nothing changed for stays the same object, so a page that
 * arrives draws none of the others again.
 */
export function readConversation(exchanges, { total = null, was = null } = {}) {
  const heads = new Map();
  const agents = [];
  const turns = exchanges.map((exchange, k) => {
    const last = exchanges[k - 1];
    const user = exchange.messages.find((one) => one.role === "user");
    const first = user ?? exchange.messages[0] ?? { role: "user", text: "" };
    const turn = {
      n: exchange.index + 1,
      index: exchange.index,
      exchange,
      at: dateOf(exchange.startedAt),
      before:
        last?.index === exchange.index - 1 ? dateOf(last.startedAt) : null,
      first: first.role,
      says: nameOf(plain(first.text), heads),
      lone: (total ?? exchanges.length) < 2,
      runs: last?.traceId !== exchange.traceId,
      earlier: agents.length,
    };
    exchange.messages.forEach((one, message) => {
      if (one.role === "agent") {
        agents.push({ n: turn.n, message, text: one.text, cut: one.cut });
      }
    });
    const kept = was?.at(exchange.index);
    return kept && isSame(kept, turn) ? kept : turn;
  });
  const byIndex = new Map(turns.map((turn) => [turn.index, turn]));
  let codes = null;
  return {
    turns,
    of: Math.max(total ?? 0, turns.at(-1)?.n ?? 0),
    at: (index) => byIndex.get(index) ?? null,
    agents,
    codes: () => {
      codes ??= new Set(
        agents
          .flatMap((one) => codeLines(one.text))
          .filter((line) => letters(line).s.length > 3),
      );
      return codes;
    },
  };
}

/** What a turn is called: "Turn 5 of 12, 02:12, broke". */
export const turnName = (turn, of, over = null) =>
  [
    `Turn ${turn.n} of ${of}`,
    turn.at && clock(turn.at),
    over?.tag && over.tag.text,
  ]
    .filter(Boolean)
    .join(", ");

/** The last thing the agent said in a turn, by its place; -1 where nothing. */
export const replyOf = (exchange) =>
  exchange.messages.findLastIndex((one) => one.role === "agent");

// ---- What is laid over the words ----

/** The marks with a letter: the quotes. */
export const quotesIn = (marks) =>
  (marks ?? []).filter((one) => one.n && !one.door && !one.bare);

/** Whether a quote stands in this message. */
export const isQuoted = (over, message) =>
  quotesIn(over?.marks.get(message)).length > 0;

/** The letters of the quotes in a turn, in their order. */
export const lettersOf = (over) =>
  over
    ? [
        ...new Set(
          [...over.marks.values(), ...over.callMarks.values()]
            .flatMap(quotesIn)
            .map((one) => one.n),
        ),
      ].sort()
    : [];

/** ", with quotes A and B", for what hides them. */
export function withQuotes(names) {
  if (!names.length) return "";
  return `, with ${names.length > 1 ? "quotes" : "quote"} ${inWords(names)}`;
}

/** Where the words stand that carry this letter or id: `{index, message,
 * call}` or null. */
export function placeOf(over, id) {
  const quote = over?.quotes.find((v) => v.n === id);
  if (quote) return quote.at;
  const carries = (marks) => marks.some((one) => one.n === id);
  for (const [index, turn] of over?.turns ?? []) {
    for (const [message, marks] of turn.marks) {
      if (carries(marks)) return { index, message };
    }
    for (const [call, marks] of turn.callMarks) {
      if (carries(marks)) return { index, message: -1, call };
    }
  }
  return null;
}

// ---- What a reply brings back ----

const found = new WeakMap();
/**
 * What a reply brings back of an earlier one: `{kind, n, m, of}` or null. Only
 * the same words or the same code, but `closely` any of it. One whose end is
 * not here is compared with none.
 */
export function repeatOf(model, turn, message, closely = false) {
  const { text, cut } = turn.exchange.messages[message];
  if (cut) return null;
  if (!found.has(turn)) found.set(turn, new Map());
  const kept = found.get(turn);
  if (!kept.has(message)) {
    const mine = model.agents.findIndex(
      (one) => one.n === turn.n && one.message === message,
    );
    const earlier = model.agents.slice(0, mine).filter((one) => !one.cut);
    kept.set(message, repeats(text, earlier));
  }
  const held = kept.get(message);
  if (!held) return null;
  return closely || ["reply", "code"].includes(held.kind) ? held : null;
}

const SAYS = {
  reply: () => "Same reply as in ",
  code: (r) => `All ${r.n} lines of the code are the same as in `,
  indent: (r) =>
    `The same ${r.n} lines of code, ${r.m} of them indented differently than in `,
  all: (r) => `It brings back all ${r.n} lines of the reply in `,
  part: (r) => `${r.n} of its ${r.m} lines were already in `,
};
/** The sentence that says so, up to "turn 2.". */
export const repeatWords = (held) => SAYS[held.kind](held);

// ---- What folds ----

const BRIEF = { chars: 200, lines: 3 };
const BRIEF_QUOTED = { chars: 420, lines: 5 };

/** A reply so short that it always stands open. */
export function isBrief(text, quoted = false) {
  const words = text.trim();
  const limit = quoted ? BRIEF_QUOTED : BRIEF;
  return sizeOf(words) <= limit.chars && lineCount(words) <= limit.lines;
}

/** Whether a turn holds a reply that can be folded to one line. */
export const folds = (turn, over = null) =>
  turn.exchange.messages.some(
    (one, message) =>
      one.role === "agent" && !isBrief(one.text, isQuoted(over, message)),
  );

/** As many characters of one message are drawn before somebody asks for the
 * rest: more would stand still for seconds. */
export const DRAWN = 40_000;

/**
 * The part of a very long message that is drawn: its beginning or, where the
 * first quote stands further down, what stands around that. `{text, from,
 * of}`, `of` the length of all of it, null where all of it is drawn.
 */
export function drawnOf(text, marks) {
  if (text.length <= DRAWN) return { text, from: 0, of: null };
  const at = Math.min(
    ...quotesIn(marks).map((one) => find(text, one.q)?.a ?? Infinity),
  );
  const from =
    Number.isFinite(at) && at > DRAWN - 2000
      ? Math.max(0, text.lastIndexOf("\n", at - DRAWN / 2) + 1)
      : 0;
  const part = text.slice(from, from + DRAWN);
  const end = part.lastIndexOf("\n");
  return {
    text: end > DRAWN / 2 ? part.slice(0, end) : part,
    from,
    of: text.length,
  };
}

// ---- Which turns are in the page ----

/** With so many turns none ever leaves the page, and more are never drawn in
 * one go: that would stand still for seconds. */
export const MANY = 24;
const LATER_TURNS = 24;
const ALL_LATER = 28;

/** The numbers of the turns that stand in the page when a conversation is
 * opened: from its beginning all of them, of a long one the first; at a turn
 * the one before it in two columns, that one, and those after it. */
export function firstTurns(turns, home, wide) {
  const all = turns.map((turn) => turn.n);
  const at = home === null ? 0 : all.indexOf(home);
  if (home === null || at < 0) {
    return all.length <= ALL_LATER ? all : all.slice(0, LATER_TURNS);
  }
  let from = at;
  if (at < 2) from = 0;
  else if (wide) from = at - 1;
  const rest = all.length - at - 1;
  return all.slice(from, rest <= ALL_LATER ? all.length : at + LATER_TURNS);
}

/** The turns that are drawn at once when every reply opens or folds, or when
 * one comes back: all of them, of a long conversation the first, the last,
 * those around the one it opened on and around the one being read. */
export function turnsAt(turns, home, reading) {
  const N = turns.at(-1)?.n ?? 0;
  const eyes = [1, home, reading, N].filter(Boolean);
  const near = (n) => eyes.some((at) => n >= at - 2 && n <= at + 3);
  return turns
    .map((turn) => turn.n)
    .filter((n) => turns.length <= MANY || near(n));
}

/**
 * Which turns a row of numbers has room for, in order; a negative number
 * stands for a gap and names the first turn it leaves out. The first, the
 * last and those of `stay` are always there, then the one being read, the
 * first of `stay` and their neighbours as far as there is room.
 */
export function chooseTurns(turns, { cost, gap, room, reading, stay = [] }) {
  const N = turns.length;
  const row = (set) => {
    const sorted = [...set].sort((p, q) => p - q);
    const out = [];
    sorted.forEach((k, i) => {
      const miss = i ? k - sorted[i - 1] - 1 : 0;
      if (miss === 1) out.push(k - 1);
      else if (miss > 1) out.push(-(sorted[i - 1] + 1));
      out.push(k);
    });
    return out;
  };
  const fits = (set) =>
    row(set).reduce((sum, k) => sum + (k < 0 ? gap : cost(turns[k - 1])), 0) <=
    room;
  const named = (list) => list.map((k) => (k < 0 ? k : turns[k - 1].n));
  const all = new Set(turns.map((_, k) => k + 1));
  if (N < 60 && fits(all)) return named(row(all));
  const placeOfTurn = (n) => turns.findIndex((turn) => turn.n === n) + 1;
  const at = placeOfTurn(reading) || 1;
  const kept = stay.map(placeOfTurn).filter(Boolean);
  const has = new Set([1, N, ...kept]);
  const add = (k) => {
    if (k < 1 || k > N || has.has(k)) return;
    has.add(k);
    if (!fits(has)) has.delete(k);
  };
  add(at);
  for (let d = 1; d < 40; d += 1) {
    [kept[0] ?? at, at].forEach((k) => {
      add(k + d);
      add(k - d);
    });
  }
  return named(row(has));
}

/** "Turns 15 to 251": what a gap in the row leaves out. `items` as
 * chooseTurns gives them, `k` the gap's place in it. */
export function gapName(turns, items, k) {
  const after = items[k - 1];
  const until = items[k + 1];
  const left = turns.filter((turn) => turn.n > after && turn.n < until);
  return left.length
    ? `Turns ${left[0].n} to ${left.at(-1).n}`
    : count(0, "turn");
}

// ---- Code a user pasted ----

// What only code looks like: a traceback, its arrows and its last line.
const TRACE =
  /^\s*(File ".*", line \d+|Traceback \(most recent call last\)|\^+\s*$)|^\w*(Error|Exception):|^\s+at \S.*:\d+\)?$/;

// How a line of code ends or begins and a line of prose does not: with a
// semicolon or a brace, with an include, an import or a definition, or as
// something that is given a value.
const CODE_LINE =
  /[;{}]\s*(\/\/.*|\/\*.*)?$|^\s*[)\]}]+[;,]?\s*$|^\s*(#\s*(include|define|pragma)\b|(from|import)\s+[\w.{*"']+(\s+import\b.*|\s+as\s+\w+)?;?\s*$|def\s+\w+\s*\(|@\w+[\w.()]*\s*$|\/\/|\/\*|\*\/|<\/?[a-z][^>]*>\s*$)|^\s*[\w.$[\]"']+\s*[-+*/:]?=\s*\S|^\s+(return|print|echo|raise|yield|self\.|this\.)/;
const FEWEST = 5;
const MOSTLY = 0.6;

// Lines from the first to the last that look like code, where most of those
// between them do.
function looksLikeCode(lines) {
  const is = lines.map((line) => CODE_LINE.test(line));
  const first = is.indexOf(true);
  const last = is.lastIndexOf(true);
  const between = lines.slice(first, last + 1);
  const filled = between.filter((line) => line.trim()).length;
  const n = is.filter(Boolean).length;
  return n >= FEWEST && n >= MOSTLY * filled ? [first, last] : null;
}

/** The stretch of a user's message that is code: a traceback, lines the
 * agent's own code (`codes`) has as well, or lines that look like nothing
 * else: `[from, to]` in characters, the line break after it included, or
 * null. */
export function pastedCode(codes, text) {
  const lines = text.split("\n");
  const is = lines.map((line) => codes.has(line.trimEnd()) || TRACE.test(line));
  const known = is.filter(Boolean).length > 2;
  const looks = looksLikeCode(lines);
  if (!known && !looks) return null;
  let [first, last] = known ? [is.indexOf(true), is.lastIndexOf(true)] : looks;
  // The agent may have only a part of the code in its own.
  if (looks && looks[0] <= last + 1 && looks[1] >= first - 1) {
    first = Math.min(first, looks[0]);
    last = Math.max(last, looks[1]);
  }
  const length = (list) => list.join("\n").length;
  const from = first ? length(lines.slice(0, first)) + 1 : 0;
  const to = from + length(lines.slice(first, last + 1));
  return [from, Math.min(text.length, to + 1)];
}

const MOST_NAMED = 10;

/**
 * The lines of a piece of code the user named in the message right before
 * ("line 33"). The number belongs to the code they ran: it is taken over only
 * where this code was found to be the same, or where the message also holds
 * the words of that line.
 */
export function namedLines(model, turn, message, lines) {
  const alike = ["code", "reply", "indent"].includes(
    repeatOf(model, turn, message, true)?.kind,
  );
  const ask = turn.exchange.messages
    .slice(0, message)
    .findLast((one) => one.role === "user");
  if (!ask) return [];
  const said = [...ask.text.matchAll(/\blines? (\d{1,6})\b/gi)];
  const numbers = [...new Set(said.map((m) => Number(m[1])))];
  // A log or a linter's output counts lines, it names none.
  if (numbers.length > MOST_NAMED) return [];
  return numbers
    .filter(
      (n) =>
        n >= 1 &&
        n <= lines.length &&
        (alike ||
          (letters(lines[n - 1]).s.length > 7 &&
            within(ask.text, lines[n - 1]))),
    )
    .sort((p, q) => p - q)
    .slice(0, 4);
}

// ---- Tool calls ----

/** What a turn's calls are called in one line: "2 tool calls, refund.status
 * failed". `names` are those that failed for good. */
export function callsWords(n, failed, names = []) {
  const own = [...new Set(names)];
  let rest = "";
  if (failed && own.length === 1) rest = `, ${own[0]} failed`;
  // How many there are is not known, so neither is how many of them failed.
  else if (n === null) rest = failed ? ", some failed" : "";
  else if (failed && failed === n) rest = n > 1 ? ", all failed" : ", failed";
  else if (failed) rest = `, ${failed} failed`;
  return `${n === null ? "Tool calls" : count(n, "tool call")}${rest}`;
}

/**
 * Of the calls of one turn, in their order: those that failed for good and
 * those that failed and that the same tool with the same input answered later,
 * which is no news any more. `{failed, later}`, both by place.
 */
export function failuresOf(calls) {
  const key = (one) => `${one.name} ${one.input}`;
  const later = new Set();
  const failed = new Set();
  calls.forEach((one, k) => {
    if (!one.failed) return;
    const again = calls.some(
      (other, at) => at > k && !other.failed && key(other) === key(one),
    );
    (again && one.kind !== "step" ? later : failed).add(k);
  });
  return { failed, later };
}
