import { ASKED } from "../reader/readerMarks";
import { count, find, letters, shared, within } from "../reader/readerText";
import { cap, dateOf } from "../reader/words";
import { countedOf } from "./readerCounts";
import { doorsOf } from "./readerDoors";
import { adds, isRead, sentenceOf, titleOf } from "./readingWords";
import { isPlaced, isQuiet, isWrong } from "./verdictModel";
import { whoOf } from "./verdictWords";

// A reading laid over the words of its conversation: where it broke, which
// words its quotes are, and what that means for every turn. The turns it
// names are found by their trace and its quotes by their text, never by a
// number: the reading counts the turns in its own way, and its numbers are
// often wrong. Pure, and made again whenever a page of the words arrives.

const REPLACED = /<[A-Z_]+(?:>|$)/g;
const isReplaced = (quote) =>
  /<[A-Z_]+/.test(quote) && !/[\p{L}\p{N}]/u.test(quote.replace(REPLACED, ""));

// Everything that was said or done in the turns that are there, in order.
// `x` is the turn's number on the screen, `index` the place among all of it,
// `part`: only a part of the message is here.
const SIDE = { user: "input", agent: "output" };
function wordsOf(exchanges, calls) {
  const out = [];
  exchanges.forEach(({ index, traceId, messages, unavailable }) => {
    const add = (place, text, tool, part = false) =>
      out.push({
        role: place.role,
        index: out.length,
        x: index + 1,
        text: String(text ?? ""),
        tool,
        part,
        at: { index, traceId, ...place },
      });
    messages.forEach(({ role, text, tool, cut }, message) =>
      add(
        { message, role },
        text,
        tool,
        Boolean(cut) || Boolean(unavailable?.includes(SIDE[role])),
      ),
    );
    // What a tool gave back is loaded on its own. It was there before the
    // reply, but stands after the words: those are looked at first.
    if (messages.some((message) => message.role === "tool")) return;
    calls?.get(traceId)?.forEach((tool, call) => {
      const text = [tool.input, tool.error, tool.result].filter(Boolean);
      add({ message: -1, role: "tool", call }, text.join("\n"));
    });
  });
  return out;
}

// Which trace a turn is that the reading or a person names.
const traceOf = (reading, turn) =>
  reading.named.find((one) => one.turn === turn)?.traceId || null;

// The reply of a recorded call that broke: the first of the quotes to hold
// words of the agent was taken from it, for a reading quotes what went wrong
// before what shows it. A quote's words are whoever's said them first.
function quotedReply(said, quotes) {
  for (const { text } of quotes) {
    const first = isReplaced(text)
      ? null
      : said.find((one) => find(one.text, text)?.exact);
    if (first?.role === "agent") return first;
  }
  return null;
}

// Until the server has said which trace broke, the quotes noted under that
// turn tell it, where one of them holds words the agent said in one trace
// only. What it said in several leaves it to the server, and so does a
// conversation of which only some turns are here.
function brokenByQuotes(said, quotes, turn) {
  for (const { text } of quotes.filter((quote) => quote.turn === turn)) {
    const traces = isReplaced(text)
      ? []
      : said
          .filter((one) => one.role === "agent" && find(one.text, text)?.exact)
          .map((one) => one.at.traceId);
    if (new Set(traces).size === 1) return traces[0];
  }
  return null;
}

// The reply that broke, and the turn it is of.
function brokenOf(exchanges, said, reading, { calls, whole }) {
  const { diagnosis, partial } = reading;
  const turn = diagnosis.broke_turn ?? null;
  if (!diagnosis.failure_present || turn === null) return null;
  const quotes = diagnosis.quotes ?? [];
  const traceId =
    traceOf(reading, turn) ||
    (partial && whole && brokenByQuotes(said, quotes, turn)) ||
    null;
  if (!traceId) return null;
  const turns = exchanges.filter((one) => one.traceId === traceId);
  if (!turns.length) return { traceId, index: null, reply: null };
  const mine = said.filter((one) => one.at.traceId === traceId);
  // A recorded call is one trace of many turns.
  if (turns.length > 1) {
    const reply = quotedReply(mine, quotes);
    return reply && { traceId, index: reply.at.index, reply };
  }
  return {
    traceId,
    index: turns[0].index,
    reply: mine.findLast((one) => one.role === "agent") ?? null,
    calls: calls?.get(traceId) ?? null,
  };
}

const QUALITY = [(at) => at.exact && at.whole, (at) => at.exact, () => true];

// Every quote, tied to the words it was taken from: those of the reply that
// broke first, then the user's there, then those of the trace it was noted
// under, else the first that hold it. A quote inside another one there says
// nothing new.
function tieQuotes(said, reading, broken) {
  const loaded = new Set(said.map((one) => one.at.traceId));
  const found = (reading.diagnosis.quotes ?? []).map((quote) => {
    const noted = traceOf(reading, quote.turn);
    const rank = (one) => {
      if (broken?.reply === one) return 0;
      if (broken?.index === one.at.index) return one.role === "user" ? 1 : 2;
      return one.at.traceId === noted ? 3 : 4;
    };
    const places = said
      .map((one) => ({ one, at: find(one.text, quote.text) }))
      .filter((place) => place.at);
    const best =
      QUALITY.map((fits) => places.filter(({ at }) => fits(at))).find(
        (list) => list.length,
      ) ?? [];
    const at = best
      .map(({ one }) => one)
      .sort((p, q) => rank(p) - rank(q) || p.index - q.index);
    return {
      q: quote.text,
      at,
      msg: at[0] ?? null,
      exact: Boolean(best[0]?.at.exact),
      away: !at.length && noted && !loaded.has(noted) ? noted : null,
    };
  });
  const covered = (one, msg) =>
    found.some(
      (other) =>
        other !== one &&
        other.at.includes(msg) &&
        letters(other.q).s.length > letters(one.q).s.length &&
        within(other.q, one.q),
    );
  const start = (one) => (one.msg ? find(one.msg.text, one.q)?.a ?? 0 : 0);
  return found
    .map((one) =>
      one.msg && covered(one, one.msg)
        ? { ...one, msg: one.at.find((msg) => !covered(one, msg)) || false }
        : one,
    )
    .filter((one) => one.msg !== false)
    .map((one) => ({
      ...one,
      also: one.msg
        ? one.at.filter(
            (msg) =>
              msg !== one.msg &&
              msg.role === one.msg.role &&
              !covered(one, msg),
          )
        : [],
    }))
    .sort(
      (p, q) =>
        (p.msg?.index ?? Infinity) - (q.msg?.index ?? Infinity) ||
        start(p) - start(q),
    )
    .map((one, k) => ({ ...one, n: String.fromCharCode(65 + k) }));
}

// The reading quotes nothing of the reply that broke, but the user does,
// later: those words are the ones to look at.
function repeatedBy(said, reply) {
  let back = null;
  said
    .filter((one) => one.role === "user" && one.index > reply.index)
    .slice(0, 2)
    .forEach((one) => {
      const held = shared(reply.text, one.text);
      if (held && (!back || held.n > back.n)) back = { ...held, msg: one };
    });
  return back;
}

const lower = (text) => text.charAt(0).toLowerCase() + text.slice(1);

// What stands under "Broke here" of what the page counted, or where the words
// of the quotes are when none is of this reply.
function notesOf({ broken, quotes, counted, back, home }) {
  const notes = [];
  if (counted?.bears) {
    const { text, rest = "", ask, q, id } = counted;
    const to = { index: ask.at.index, at: "ask", v: id };
    notes.push(
      rest
        ? {
            text: `${cap(text)} `,
            to: { ...to, text: "the user asked for" },
            rest,
          }
        : {
            text: `${cap(text)}, the user asked for `,
            to: { ...to, text: `“${q}”` },
            rest: ".",
          },
    );
  }
  const { reply } = broken;
  if (!reply?.text.trim() || !quotes.length) return notes;
  // One that was not found may well be of this reply.
  if (quotes.some((v) => !v.msg || v.msg === reply || v.also.includes(reply))) {
    return notes;
  }
  const none = "The reading quotes no words of this reply";
  const first =
    quotes.find((v) => v.msg?.role === "agent") ?? quotes.find((v) => v.msg);
  if (back) {
    notes.push({
      text: `${none}. Marked is what the user repeats in `,
      to: {
        index: back.msg.at.index,
        at: "ask",
        text: `turn ${back.msg.x}`,
      },
      rest: ".",
    });
  } else if (first?.msg.x === home) {
    notes.push({ text: `${none}, but of what was asked.` });
  } else if (first) {
    const user = first.msg.role === "user";
    notes.push({
      text: `${none}. Quote ${first.n} is in `,
      to: {
        index: first.msg.at.index,
        at: user ? "ask" : "reply",
        text: `turn ${first.msg.x}`,
      },
      rest: ".",
    });
  }
  return notes;
}

// The call the broken reply rests on: the last one that gave a result, a
// failed one only where none did.
function proofOf({ calls, reply }, said) {
  const mine = reply
    ? said.filter((one) => one.at.index === reply.at.index)
    : [];
  const before = mine.filter((one) => one.index < reply?.index && one.tool);
  const list = (calls ?? before.map((one) => one.tool)).filter(
    (one) => one.kind !== "step",
  );
  const call = list.findLast((one) => !one.failed) ?? list.at(-1);
  if (!call) return null;
  const got = (call.failed ? call.error : call.result) || "";
  const line = got.trim().split("\n")[0] || "nothing returned";
  return `${call.name}: ${call.failed ? "failed, " : ""}${line}`;
}

/** What the people who checked a reading say about where it broke. */
function saidOf(reading, exchanges) {
  const newest = reading.verdicts[0] ?? null;
  const turn = reading.diagnosis.broke_turn ?? null;
  const placed = isWrong(newest) && isPlaced(newest) ? newest.turn : null;
  const traceId = placed === null ? null : traceOf(reading, placed);
  return {
    newest,
    quiet: isQuiet(newest, turn),
    by: newest ? whoOf(newest) : "",
    // Their place, as far as it is loaded; the reading's own said again.
    same: placed !== null && placed === turn,
    index:
      placed === null
        ? null
        : exchanges.find((one) => one.traceId === traceId)?.index ?? null,
  };
}

const NOTHING = () => ({
  marks: new Map(),
  callMarks: new Map(),
  here: null,
  tag: null,
  proof: null,
  answers: false,
  above: null,
});

/**
 * What the reading means for the turns that are loaded (ReadingOver in
 * screenTypes). `calls` holds the tool calls that were read, by trace, `whole`
 * says that every turn is loaded. Null without a reading a model made.
 */
export function readingOver(
  exchanges,
  reading,
  { calls = null, whole = true } = {},
) {
  if (!reading || !isRead(reading.diagnosis)) return null;
  const { diagnosis, outcome } = reading;
  const failed = Boolean(diagnosis.failure_present);
  const said = wordsOf(exchanges, calls);
  const broken = brokenOf(exchanges, said, reading, { calls, whole });
  const reply = broken?.reply ?? null;
  const there = Boolean(broken) && broken.index !== null;
  const people = saidOf(reading, exchanges);
  const quotes = tieQuotes(said, reading, broken);
  const home = there ? broken.index + 1 : null;
  const isQuoted = (one) =>
    quotes.some((v) => v.msg === one || v.also.includes(one));
  const back = reply && !isQuoted(reply) ? repeatedBy(said, reply) : null;

  // The parts that count and look up names read this shape.
  const title = titleOf(diagnosis, outcome);
  const why = sentenceOf(diagnosis).replace(/\s+/g, " ");
  const model = {
    title,
    why,
    failed,
    unread: false,
    msgs: said,
    broken: reply,
    brokeAt: home,
    ev: quotes,
    // A turn the sentence names by its number is known where the server said
    // which trace that is.
    turns: reading.named.flatMap(({ turn, traceId }) => {
      const at = exchanges.find((one) => one.traceId === traceId);
      return at ? [{ no: turn, n: at.index + 1 }] : [];
    }),
  };
  const counted = failed && reply ? countedOf(model) : null;
  if (counted) {
    const held = quotes.find(
      (v) => v.msg === counted.ask && within(v.q, counted.q),
    );
    counted.id = held?.n ?? ASKED;
  }
  model.counted = counted;
  const doors = doorsOf(model);

  // Red is the best knowledge there is: quiet once a person found the reading
  // wrong, and where the fault is a measure and not the words quoted.
  const isRed = (msg) =>
    Boolean(reply) && msg === reply && !people.quiet && !counted?.bears;
  const mute = there && !reply;
  const borneOut =
    mute ||
    !quotes.length ||
    Boolean(back) ||
    Boolean(counted?.bears) ||
    quotes.some((v) => v.msg?.x === home);

  const turns = new Map();
  const over = (index) => {
    if (!turns.has(index)) turns.set(index, NOTHING());
    return turns.get(index);
  };
  const mark = (msg, one) => {
    const { index, message, call } = msg.at;
    const to = over(index);
    const [list, key] =
      call === undefined ? [to.marks, message] : [to.callMarks, call];
    list.set(key, [...(list.get(key) ?? []), one]);
  };
  quotes.forEach((v) =>
    [v.msg, ...v.also]
      .filter(Boolean)
      .forEach((msg) => mark(msg, { q: v.q, n: v.n, red: isRed(msg) })),
  );
  if (back) mark(reply, { q: back.q, n: null, red: false });
  if (counted?.id === ASKED) {
    mark(counted.ask, { q: counted.q, n: ASKED, red: false, bare: true });
  }
  doors
    .filter((one) => one.msg && !one.v)
    .forEach(({ msg, q, id }) =>
      mark(msg, { q, n: id, red: false, door: true }),
    );

  if (failed && there) {
    const turn = over(broken.index);
    const mode = diagnosis.mode ?? "";
    // The stored reason, only where the reading has no sentence.
    const reason =
      !diagnosis.sentence?.trim() && adds(mode, title, why) ? lower(mode) : "";
    const by = people.same && !people.quiet ? `, by ${people.by}` : "";
    turn.here = {
      message: reply ? reply.at.message : null,
      text: people.quiet ? "The reading says it broke here" : `Broke here${by}`,
      reason: mute ? "the agent did not answer" : reason,
      red: !people.quiet && (borneOut || people.same),
      notes: people.quiet
        ? []
        : notesOf({ broken, quotes, counted, back, home }),
    };
    turn.tag = people.quiet
      ? {
          text: "AI: broke",
          red: false,
          tip: `The reading says it broke here. ${cap(people.by)} found it wrong.`,
        }
      : { text: `broke${by}`, red: turn.here.red };
    if (!people.quiet && !turn.here.red) {
      turn.tag.tip =
        "The reading says it broke here. None of its quotes was found in this turn.";
    }
    if (!people.quiet) turn.proof = proofOf(broken, said);
  }
  if (people.index !== null && !people.same) {
    const turn = over(people.index);
    const last = said.findLast(
      (one) => one.at.index === people.index && one.role === "agent",
    );
    turn.here = {
      message: last ? last.at.message : null,
      text: `Broke here, by ${people.by}`,
      red: true,
      notes: [],
    };
    turn.tag = { text: `broke, by ${people.by}`, red: true };
  }
  // What the agent says when the user objects: its first lines, not its first
  // words.
  const objects = there
    ? quotes.find((v) => v.msg?.role === "user" && v.msg.x > home)
    : null;
  if (objects) over(objects.msg.at.index).answers = true;

  const readAt = dateOf(diagnosis.read_at);
  const late = readAt
    ? exchanges.find((one) => dateOf(one.startedAt) > readAt)
    : null;
  if (late) over(late.index).above = "What follows came after the reading.";
  // Of a long call the answer leaves out messages, which are no turns here.
  exchanges.forEach(({ index, traceId, omittedBefore: gap }, k) => {
    if (!(gap > 0)) return;
    const call = exchanges[k - 1]?.traceId === traceId;
    const what = call ? count(gap, "message") : count(gap, "turn");
    const { above } = over(index);
    over(index).above = [
      `${what} before this ${gap > 1 ? "are" : "is"} not shown here${call ? ", nor counted among the turns" : ""}.`,
      above,
    ]
      .filter(Boolean)
      .join(" ");
  });
  let brokeAt = people.quiet ? people.index : null;
  if (failed && there && !people.quiet) brokeAt = broken.index;
  return {
    failed,
    quotes: quotes.map(({ q, n, msg, also, exact, away }) => ({
      n,
      text: q,
      at: msg?.at ?? null,
      also: also.map((one) => one.at),
      exact,
      red: isRed(msg),
      replaced: !msg && isReplaced(q),
      away,
    })),
    broke: broken && {
      traceId: broken.traceId,
      index: broken.index,
      message: reply ? reply.at.message : null,
      borneOut,
    },
    brokeAt,
    lookedIn: exchanges.length,
    lateFrom: late?.index ?? null,
    turns,
    // For the claim alone: what it says and where its names and numbers lead.
    title,
    why,
    doors: doors.map(({ from, to, id, n, msg, v }) => ({
      from,
      to,
      id: v && v.n !== ASKED ? v.n : id,
      index: n ? n - 1 : msg.at.index,
      role: msg?.role ?? null,
      quote: v && v.n !== ASKED ? v.n : null,
      turn: Boolean(n),
    })),
    counted: counted && {
      bears: counted.bears,
      subject: counted.subject,
      text: counted.text,
      asked: counted.q,
      index: counted.ask.at.index,
    },
  };
}
