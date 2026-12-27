import {
  codeLines,
  count,
  find,
  grouped,
  letters,
  lineCount,
  plain,
  repeats,
  shared,
  sizeOf,
  tidy,
  within,
} from "./readerText";
import { cap, clock, dateOf, inWords, WHO } from "./words";
import {
  adds,
  endingOf,
  evalsOf,
  isRead,
  missedOf,
  nameOf,
  reactionOf,
  sentenceOf,
  titleOf,
  wantedOf,
} from "../reading/readingWords";
import { ASKED, countedOf } from "../reading/readerCounts";
import { doorsOf } from "../reading/readerDoors";
import { hereName } from "../reading/verdictWords";

// What the transcript endpoint sends, as the reader shows it: the turns with
// their messages, each quote of the reading tied to the message whose words
// it is, what does not fit between the two, and the turn the reader opens
// on. Pure: the same answer always gives the same screen.

const LANGS = {
  english: "en",
  arabic: "ar",
  chinese: "zh",
  russian: "ru",
  japanese: "ja",
  korean: "ko",
  spanish: "es",
  french: "fr",
  german: "de",
  portuguese: "pt",
  italian: "it",
  turkish: "tr",
  persian: "fa",
  hebrew: "he",
  hindi: "hi",
  polish: "pl",
  dutch: "nl",
  vietnamese: "vi",
  ukrainian: "uk",
  indonesian: "id",
};

const langOf = (chips) => {
  const value = chips?.find((chip) => chip?.key === "language")?.value;
  return LANGS[String(value || "").toLowerCase()] || null;
};

// The messages by turn. A recorded call is one turn for the server: each
// time the caller speaks again a new one begins here, and those are counted
// on the page. Else the number shown is the stored one, also when turns are
// left out.
function turnsOf(messages, exchanges) {
  const facts = new Map((exchanges ?? []).map((item) => [item.turn, item]));
  const turns = [];
  messages.forEach((message) => {
    let turn = turns.at(-1);
    const again =
      message.role === "user" && turn?.msgs.some((m) => m.role === "agent");
    if (!turn || turn.turn !== message.turn || again) {
      const known = facts.get(message.turn);
      const first = turn?.turn !== message.turn;
      turn = {
        n: turns.length + 1,
        turn: message.turn,
        msgs: [],
        at: first ? dateOf(known?.started_at) : null,
        latency: (first && known?.latency_ms) || null,
        traceUrl: known?.trace_url || null,
      };
      turns.push(turn);
    }
    turn.msgs.push(message);
    message.x = turn.n;
  });
  const split = turns.some((x, k) => k > 0 && x.turn === turns[k - 1].turn);
  turns.forEach((x, k) => {
    x.no = split ? x.n : x.turn;
    // How long the whole call took is not how long its first turn did.
    if (x.turn === turns[k + 1]?.turn) x.latency = null;
  });
  return { turns, split };
}

// A call that failed and that the same tool with the same input answered
// later in the turn is no news any more. A step of the agent itself is no
// tool.
function readTools(turn) {
  const tools = turn.msgs.filter((message) => message.role === "tool");
  const key = ({ tool }) => `${tool?.name} ${tool?.input}`;
  tools.forEach((message) => {
    message.own =
      message.tool?.kind === "step" ? message.tool.step_kind || "step" : null;
    message.bad = message.tool?.status === "error";
  });
  tools.forEach((message) => {
    message.later =
      message.bad &&
      !message.own &&
      tools.some(
        (other) =>
          other.index > message.index &&
          !other.bad &&
          key(other) === key(message),
      );
  });
}

// Every quote, tied to the message whose words it is by searching the text:
// the broken reply first, else the turn the reading named, else the first
// that holds it. A quote inside another one there says nothing new.
function tieQuotes(quotes, messages) {
  const found = quotes.map((quote) => {
    const places = messages
      .map((message) => [message, find(message.text, quote.text)])
      .filter(([, at]) => at);
    const best =
      [
        places.filter(([, at]) => at.exact && at.whole),
        places.filter(([, at]) => at.exact),
        places,
      ].find((list) => list.length) || [];
    const at = best.map(([message]) => message);
    return {
      q: quote.text,
      turn: quote.turn,
      at,
      exact: Boolean(best[0]?.[1].exact),
      msg:
        at.find((message) => message.broke) ||
        at.find((message) => message.turn === quote.turn) ||
        at[0] ||
        null,
    };
  });
  const covered = (one, message) =>
    found.some(
      (other) =>
        other !== one &&
        other.at.includes(message) &&
        letters(other.q).s.length > letters(one.q).s.length &&
        within(other.q, one.q),
    );
  found.forEach((one) => {
    if (one.msg && covered(one, one.msg)) {
      one.msg = one.at.find((message) => !covered(one, message)) || false;
    }
  });
  const place = (one) => (one.msg ? find(one.msg.text, one.q)?.a ?? 0 : 0);
  const ties = found
    .filter((one) => one.msg !== false)
    .map((one) => ({
      q: one.q,
      turn: one.turn,
      msg: one.msg,
      exact: one.exact,
      also: one.msg
        ? one.at.filter(
            (message) =>
              message !== one.msg &&
              message.role === one.msg.role &&
              !covered(one, message),
          )
        : [],
    }))
    .sort(
      (p, q) =>
        (p.msg?.index ?? Infinity) - (q.msg?.index ?? Infinity) ||
        place(p) - place(q),
    );
  // Turns have numbers, quotes have letters: nobody takes one for the other.
  ties.forEach((one, k) => {
    one.n = String.fromCharCode(65 + k);
    one.red = Boolean(one.msg?.broke);
  });
  return ties;
}

// What a turn is known by in the list of turns: the user's words, else what
// stands first in it. One that begins like an earlier turn (the same task
// pasted again) begins where it differs from it.
const ALIKE = 24;
function nameTurns(turns) {
  const heads = new Map();
  turns.forEach((x) => {
    x.first = x.msgs.find((message) => message.role === "user") || x.msgs[0];
    const words = plain(x.first.text);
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
    x.says = `${from ? "… " : ""}${words.slice(from)}` || "No words";
    if (head.length === ALIKE) heads.set(head, [...earlier, words]);
  });
}

// What the AI had before it: turns that came after its reading, and turns or
// messages it was not given.
function readUnread(model, readAt) {
  model.turns.forEach((x) => {
    x.unseen = null;
    if (readAt && x.at && x.at > readAt) x.unseen = "late";
    else if (x.msgs.every((message) => message.read === "none")) {
      x.unseen = "none";
    }
  });
  model.late = model.turns.filter((x) => x.unseen === "late");
  model.skipped = model.turns.filter((x) => x.unseen === "none");
  model.inPart = model.msgs.filter((message) => message.read === "part").length;
}

/**
 * The conversation as the reader shows it. `data` is the transcript
 * endpoint's answer, `labels` the project's words for the outcomes.
 */
export function readConversation(data, { labels } = {}) {
  const diagnosis = data.diagnosis ?? null;
  const one = data.unit_label?.one || "session";
  const unread = !isRead(diagnosis);
  const failed = !unread && Boolean(diagnosis.failure_present);
  const msgs = (data.turns ?? []).map((message) => ({
    ...message,
    text: String(message.text ?? ""),
    turn: message.turn ?? 1,
    // Only a reading that found a failure says where it broke.
    broke: failed && Boolean(message.broke),
  }));
  const { turns, split } = turnsOf(msgs, data.exchanges);
  const model = {
    id: String(data.unit_id ?? ""),
    one,
    data,
    diagnosis,
    labels,
    outcome: data.outcome,
    msgs,
    turns,
    unread,
    failed,
    of: split
      ? turns.length
      : Math.max(turns.at(-1)?.no || 0, diagnosis?.metrics?.turns || 0),
    broken: failed ? msgs.find((message) => message.broke) || null : null,
    // The reading names a turn that is there but holds no reply, or one that
    // is not there: two things to say, never "it does not say".
    mute: false,
    astray: null,
    lang: langOf(data.chips),
    startedAt: dateOf(data.started_at),
  };
  model.brokeAt = model.broken?.x || null;
  const named = failed ? diagnosis.broke_turn ?? null : null;
  if (failed && !model.broken && msgs.length && named !== null && !split) {
    const there = turns.find((x) => x.no === named);
    if (there) {
      model.brokeAt = there.n;
      model.mute = !there.msgs.some((message) => message.role === "agent");
    } else model.astray = named;
  }
  turns.forEach(readTools);
  nameTurns(turns);
  readUnread(model, unread ? null : dateOf(diagnosis.read_at));

  model.title = titleOf(diagnosis, data.outcome, labels);
  model.why = sentenceOf(diagnosis, one).replace(/\s+/g, " ");
  model.want = unread ? "" : wantedOf(diagnosis);
  model.missed = missedOf(diagnosis);
  model.evals = evalsOf(diagnosis);
  const users = msgs.filter((message) => message.role === "user");
  model.name = nameOf(diagnosis, { ask: users[0]?.text, id: model.id, one });

  // One single message and nothing after the break can't show how the user
  // took it.
  const after = !model.brokeAt || users.some((m) => m.x > model.brokeAt);
  const lone = msgs.length > 0 && users.length < 2 && !after;
  const took = lone ? { text: "", more: "" } : reactionOf(diagnosis);
  const ending = (reaction) =>
    endingOf({
      diagnosis,
      outcome: data.outcome,
      labels,
      title: model.title,
      reaction,
    });
  model.ending = ending(took.text);
  model.endingMore = took.more ? ending(took.more) : null;

  model.ev = unread ? [] : tieQuotes(diagnosis.quotes ?? [], msgs);
  // Quotes the reading takes from the reply that broke, but that are not in
  // it: evidence that is not there.
  const brokeTurn = model.brokeAt ? turns[model.brokeAt - 1].turn : null;
  model.lost = model.brokeAt
    ? model.ev.filter((v) => !v.msg && v.turn === brokeTurn)
    : [];
  // None of its quotes is there: then the page knows of nothing that bears
  // the claim out, and says so before it.
  model.unfounded =
    failed &&
    msgs.length > 0 &&
    model.ev.length > 0 &&
    model.ev.every((v) => !v.msg);
  // Where the reading quotes what the user said after the break, the reply
  // to that is the best witness.
  model.answer =
    (model.brokeAt &&
      model.ev.find((v) => v.msg?.role === "user" && v.msg.x > model.brokeAt)
        ?.msg.x) ||
    null;
  const agents = msgs.filter((message) => message.role === "agent");
  model.codes = new Set(
    agents
      .flatMap((message) => codeLines(message.text))
      .filter((line) => letters(line).s.length > 3),
  );
  // The reading quotes nothing of the reply that broke, but the user does,
  // later: those words are the ones to look at.
  model.back = null;
  if (model.broken && !quoted(model, model.broken)) {
    users
      .filter((message) => message.x > model.brokeAt)
      .slice(0, 2)
      .forEach((message) => {
        const held = shared(model.broken.text, message.text);
        if (held && (!model.back || held.n > model.back.n)) {
          model.back = { ...held, x: message.x };
        }
      });
  }
  model.agents = agents;
  model.compared = new Map();
  // What the page counted of the claim itself. Where that bears it out the
  // fault is a measure or something missing, not the words quoted of the
  // reply: they are not red, and what was asked for is marked.
  model.counted = failed ? countedOf(model) : null;
  if (model.counted) {
    const { ask, q } = model.counted;
    const held = model.ev.find((v) => v.msg === ask && within(v.q, q));
    model.counted.id = held?.n ?? ASKED;
  }
  if (model.counted?.bears) {
    model.ev.forEach((one) => {
      one.red = false;
    });
  }
  // The names and numbers of the sentence that stand in the conversation.
  model.doors = doorsOf(model);
  // Resolved or partly so, although it broke earlier: the end of the
  // conversation is where that shows.
  model.mended =
    failed &&
    Boolean(model.brokeAt) &&
    ["resolved", "partial"].includes(data.outcome) &&
    turns.length > model.brokeAt;
  // The turn the reader opens on: where it broke; without a break the one
  // the reading quotes, else the last; unread, the first.
  model.home =
    model.brokeAt ||
    (unread
      ? Math.min(1, turns.length)
      : model.ev.find((v) => v.msg)?.msg.x || turns.length);
  return model;
}

/** The number a turn is called by. */
export const noOf = (model, n) => model.turns[n - 1].no;

/** What a turn is called: "Turn 5 of 12, 02:12, broke here". `verdict` is
 * what people say of the reading (readVerdict). */
export const turnName = (model, x, verdict) =>
  `Turn ${x.no} of ${model.of}${x.at ? `, ${clock(x.at)}` : ""}${hereName(model, x.n, verdict)}`;

/** The quotes taken from these messages. */
export const quotesOf = (model, msgs) =>
  model.ev.filter((v) => v.msg && msgs.includes(v.msg));

/** Whether the reading quotes words that stand in this message. */
export function quoted(model, message) {
  return model.ev.some((v) => v.msg === message || v.also.includes(message));
}

/** ", with quotes A and B", for what hides them. */
export function withQuotes(model, msgs) {
  const letters1 = quotesOf(model, msgs).map((v) => v.n);
  if (!letters1.length) return "";
  return `, with ${letters1.length > 1 ? "quotes" : "quote"} ${inWords(letters1)}`;
}

/** What a quote is, for its accessible name. */
export function aboutQuote(model, v, verdict) {
  if (!v.msg) return "not found in the text";
  const broke = verdict?.quiet
    ? "where the reading says it broke"
    : "where it broke";
  return `${WHO[v.msg.role]}, turn ${noOf(model, v.msg.x)}${v.red ? `, ${broke}` : ""}`;
}

/** The marks a message carries: `[{q, n, red}]`; what the user repeats of
 * the broken reply has no letter, and a name or number of the sentence that
 * stands outside of every quote is a `door`. */
export function marksOf(model, message) {
  const marks = model.ev
    .filter((v) => v.msg === message || v.also.includes(message))
    .map((v) => ({
      q: v.q,
      n: v.n,
      red: Boolean(message.broke) && !model.counted?.bears,
    }));
  if (model.back && message === model.broken) {
    marks.push({ q: model.back.q, n: null, red: false });
  }
  const { counted } = model;
  if (counted?.ask === message && counted.id === ASKED) {
    marks.push({ q: counted.q, n: ASKED, red: false, bare: true });
  }
  return [...marks, ...doorsIn(model, message)];
}

/** The names and numbers of the sentence that lead to words of this message
 * no quote holds. */
export const doorsIn = (model, message) =>
  model.doors
    .filter((one) => one.msg === message && !one.v)
    .map(({ q, id }) => ({ q, n: id, red: false, door: true }));

/** What a letter or an underlined name of the sentence leads to, or what was
 * asked for: `{msg, q}`. */
export const placeOf = (model, id) =>
  id === ASKED
    ? { msg: model.counted.ask, q: model.counted.q }
    : model.ev.find((v) => v.n === id) ??
      model.doors.find((one) => one.id === id);

/**
 * What a reply brings back of an earlier one, counted once: at the broken
 * reply any of it, at any other only the same words or the same code. One
 * whose end is not here is compared with none.
 */
export function repeatOf(model, message) {
  if (message.role !== "agent" || message.cut) return null;
  if (!model.compared.has(message.index)) {
    const earlier = model.agents
      .filter((other) => other.index < message.index && !other.cut)
      .map((other) => ({ n: other.x, text: other.text }));
    model.compared.set(message.index, repeats(message.text, earlier));
  }
  const found = model.compared.get(message.index);
  if (!found) return null;
  return message.broke || ["reply", "code"].includes(found.kind) ? found : null;
}

const SAYS = {
  reply: () => "this reply is the same as in ",
  code: (r) => `all ${r.n} lines of the code are the same as in `,
  indent: (r) =>
    `the same ${r.n} lines of code, ${r.m} of them indented differently than in `,
  all: (r) => `it brings back all ${r.n} lines of the reply in `,
  part: (r) => `${r.n} of its ${r.m} lines were already in `,
};
/** The one sentence the page itself vouches for, up to "turn 2.". */
export const checkedWords = (found) => `Checked: ${SAYS[found.kind](found)}`;

/** The reason after "Broke here", only where the reading has no sentence:
 * beside one the stored reason says the same again in the words of the
 * trade. */
export const reasonOf = (model) => {
  const { mode = "", sentence = "" } = model.diagnosis ?? {};
  return !sentence.trim() && adds(mode, model.title, model.why)
    ? cap(mode)
    : "";
};

/** Whether something supports that it broke there: words quoted from that
 * turn, the user who repeats its reply, or what the page counted in it. Where
 * every quote is from elsewhere, or is not in the text, "Broke here" is not
 * red. */
export const isBorneOut = (model) =>
  model.mute ||
  !model.ev.length ||
  Boolean(model.back) ||
  Boolean(model.counted?.bears) ||
  model.ev.some((v) => v.msg?.x === model.brokeAt);

/** Whether "Broke here" at this turn is red: at the place a person names
 * always, at the reading's where something bears it out. */
export const isRedAt = (model, n, verdict) =>
  verdict?.at === n || (n === model.brokeAt && isBorneOut(model));

/** What stands under "Broke here" when its words can't be marked: `{lost}`
 * when the quoted words are not in the reply, `{none, back, first}` when the
 * reading quotes none of it: `first` leads to the agent's words it does
 * quote, else to the user's. */
export function brokeNotes(model, message, verdict) {
  const lost = model.lost.map((v) => v.n);
  const none =
    Boolean(message?.text.trim()) &&
    model.ev.length > 0 &&
    !quoted(model, message) &&
    !lost.length;
  const found = model.ev.filter((v) => v.msg);
  const said = found.find((v) => v.msg.role === "agent") ?? found[0] ?? null;
  return {
    lost,
    none,
    back: none ? model.back : null,
    first: none ? said : null,
    red: isRedAt(model, model.brokeAt, verdict),
  };
}

const some = (list) =>
  list.length === 1
    ? `turn ${list[0].no}`
    : `turns ${list[0].no} to ${list.at(-1).no}`;

/**
 * What does not fit between the reading and the words, as
 * `[{text, ref: {n, text}, rest, quote}]`: nothing where everything fits.
 */
export function misfits(model) {
  const out = [];
  const { missed, late, skipped, turns, msgs, counted } = model;
  if (counted && !counted.bears) {
    out.push({
      text: `The reading finds the ${counted.subject} wrong: the reply has ${counted.text}, the user asked for `,
      ref: { n: counted.ask.x, text: `“${tidy(counted.q)}”` },
      rest: ".",
    });
  }
  if (missed.evals.length) {
    out.push({
      text: `${inWords(missed.evals)} failed it, the reading found no failure.`,
    });
  }
  if (missed.errors) {
    out.push({
      text: `${count(missed.errors, "step")} failed, the reading does not mention ${missed.errors === 1 ? "it" : "them"}.`,
    });
  }
  if (late.length) {
    out.push({
      text: `${count(late.length, "turn")} came after the reading: `,
      ref: { n: late[0].n, text: some(late) },
      rest: ".",
    });
  }
  if (!model.unread && skipped.length) {
    const others = skipped.length - 1;
    out.push({
      text: `The AI read ${grouped(turns.length - skipped.length)} of these ${count(turns.length, "turn")}, not `,
      ref: { n: skipped[0].n, text: `turn ${skipped[0].no}` },
      rest: others ? ` and ${count(others, "other")}.` : ".",
    });
  } else if (!model.unread && model.inPart) {
    out.push({
      text: `The AI read ${count(model.inPart, "long message")} only in part.`,
    });
  }
  if (msgs.length && model.failed && !model.brokeAt) {
    out.push({
      text:
        model.astray !== null
          ? `The reading names turn ${model.astray}; ${turns.length === 1 ? "one turn is" : `${turns.length} turns are`} stored of this ${model.one}.`
          : "The reading does not say in which turn it broke.",
    });
  }
  if (msgs.length) {
    model.ev.forEach((v) => {
      if (!v.msg) {
        out.push({
          text: `Quote ${v.n} is not in the text: `,
          quote: tidy(v.q),
        });
      } else if (!v.exact) {
        out.push({
          text: `Quote ${v.n} stands in the text with other punctuation.`,
        });
      }
    });
  }
  return out;
}

// ---- What folds ----

const BRIEF = { chars: 200, lines: 3 };
const BRIEF_QUOTED = { chars: 420, lines: 5 };

/** A reply so short that it always stands open. */
export function isBrief(model, message) {
  const text = message.text.trim();
  const limit = quoted(model, message) ? BRIEF_QUOTED : BRIEF;
  return sizeOf(text) <= limit.chars && lineCount(text) <= limit.lines;
}

/** Whether a turn holds a reply that is folded until it is opened. */
export const folds = (model, turn) =>
  turn.msgs.some(
    (message) => message.role === "agent" && !isBrief(model, message),
  );

const LATER_TURNS = 24;
const ALL_LATER = 28;

/** The turns that stand in the page when a conversation is opened: the one
 * before the break in two columns, the break, and those after it. */
export function firstTurns(model, wide) {
  const N = model.turns.length;
  const { home } = model;
  if (!N) return [];
  let from = home;
  if (home <= 2) from = 1;
  else if (wide) from = home - 1;
  const to = N - home <= ALL_LATER ? N : home + LATER_TURNS;
  return model.turns.slice(from - 1, to).map((x) => x.n);
}

/** More turns than this are never drawn in one go: that would stand still
 * for seconds. */
export const MANY = 24;

/** The turns that are drawn at once when every reply opens or folds, or when
 * one comes back: all of them, of a long conversation the first, the last,
 * those around the break and around the one being read. */
export function turnsAt(model, reading) {
  const N = model.turns.length;
  const near = (n) =>
    [1, model.home, reading, N].some((at) => n >= at - 2 && n <= at + 3);
  return model.turns.map((x) => x.n).filter((n) => N <= MANY || near(n));
}

/**
 * Which turns a list has room for, in order; a negative number stands for a
 * gap and names the first turn it leaves out. First, last, the broken one,
 * the one a person named (`also`) and the quoted ones always stay, then the
 * one being read and the neighbours of the broken one as far as there is
 * room.
 */
export function chooseTurns(model, { cost, gap, room, reading, also = null }) {
  const N = model.turns.length;
  const row = (set) => {
    const sorted = [...set].sort((p, q) => p - q);
    const out = [];
    sorted.forEach((n, k) => {
      const miss = k ? n - sorted[k - 1] - 1 : 0;
      if (miss === 1) out.push(n - 1);
      else if (miss > 1) out.push(-(sorted[k - 1] + 1));
      out.push(n);
    });
    return out;
  };
  const fits = (set) =>
    row(set).reduce((sum, n) => sum + (n < 0 ? gap : cost(n)), 0) <= room;
  const all = new Set(model.turns.map((x) => x.n));
  if (N < 60 && fits(all)) return row(all);
  const has = new Set([
    1,
    N,
    model.home,
    also ?? model.home,
    ...model.ev.filter((v) => v.msg).map((v) => v.msg.x),
  ]);
  const add = (n) => {
    if (n < 1 || n > N || has.has(n)) return;
    has.add(n);
    if (!fits(has)) has.delete(n);
  };
  add(reading);
  for (let d = 1; d < 40; d += 1) {
    [model.home, reading].forEach((n) => {
      add(n + d);
      add(n - d);
    });
  }
  return row(has);
}

/** "Turns 15 to 251, not read by the AI": what a gap leaves out. */
export function gapName(model, items, k) {
  const left = model.turns.slice(-items[k] - 1, items[k + 1] - 1);
  const unseen = left.filter((x) => x.unseen === "none").length;
  const part = unseen < left.length ? "some " : "";
  return `Turns ${left[0].no} to ${left.at(-1).no}${unseen ? `, ${part}not read by the AI` : ""}`;
}

// What only code looks like, for the code a user pastes: a traceback, its
// arrows and its last line.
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
 * agent's own code has as well, or lines that look like nothing else: `[from,
 * to]` in characters, the line break after it included, or null. */
export function pastedCode(model, text) {
  const lines = text.split("\n");
  const is = lines.map(
    (line) => model.codes.has(line.trimEnd()) || TRACE.test(line),
  );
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
export function namedLines(model, message, lines) {
  const alike = ["code", "reply", "indent"].includes(
    repeatOf(model, message)?.kind,
  );
  const ask = model.msgs
    .filter((m) => m.role === "user" && m.index < message.index)
    .at(-1);
  if (!ask || ask.x !== message.x) return [];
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
