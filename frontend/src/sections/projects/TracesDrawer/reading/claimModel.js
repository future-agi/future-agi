import { count, grouped, letters, same, tidy } from "../reader/readerText";
import { dot, inWords } from "../reader/words";
import { readSessionEval } from "../SessionEvalsList";
import {
  endingOf,
  missedOf,
  reactionOf,
  scored,
  wantedOf,
} from "./readingWords";
import { isPlaced, isQuiet } from "./verdictModel";

// What the claim says beside its title and its sentence: where it broke and
// where its quotes stand, what does not fit between it and the words, how it
// ended, and what evals say, counted from the results the Evals tab shows.
// Pure.

/**
 * The letters of the quotes by the turn they stand in: `{broke, own, others}`:
 * `broke` is the turn that broke by the best knowledge there is (its number,
 * null where it is not loaded or nowhere), `own` the letters there, `others`
 * `[{n, letters}]`. A quote from elsewhere never passes for the proof.
 */
export function spotsOf(over) {
  const broke = over.brokeAt === null ? null : over.brokeAt + 1;
  const by = new Map();
  over.quotes.forEach((quote) => {
    if (!quote.at) return;
    const n = quote.at.index + 1;
    by.set(n, [...(by.get(n) ?? []), quote]);
  });
  return {
    broke,
    own: by.get(broke) ?? [],
    others: [...by]
      .filter(([n]) => n !== broke)
      .map(([n, quotes]) => ({ n, quotes })),
  };
}

const FAILED = /\b(fail|error|time[ds]?[ -]?out|crash|exception|abort)/i;

// A run that failed, and a claim that says nothing of it: the record knows
// more than the reading.
function runMisfit(over, exchanges, claim) {
  if (!over.failed) return null;
  const at = over.broke?.index ?? null;
  const run = exchanges.find(
    (one) => one.failure !== null && (at === null || one.index === at),
  );
  if (!run || FAILED.test(claim)) return null;
  const why = dot(run.failure);
  if (why && letters(claim).s.includes(letters(run.failure).s)) return null;
  return {
    text: `The run failed${why ? `: ${why}` : "."} The reading does not mention it.`,
  };
}

// What the record knows to have failed. The number stored with a reading is that
// of the traces that hold something failed: the turns of a session, and 1 of a
// run or a call, whose failed calls are counted where all of them are here.
function failedIn({ errors, exchanges, one }) {
  if (one === "session") return `Something failed in ${count(errors, "turn")}`;
  const failed = exchanges
    .flatMap((exchange) => exchange.messages)
    .filter((message) => message.tool?.failed);
  const all = exchanges.every((exchange) => exchange.toolCount !== null);
  return all && failed.length
    ? `${count(failed.length, "step")} failed`
    : `Something failed in this ${one}`;
}

/**
 * What does not fit between the reading and the words, as `[{text, to, rest,
 * quote, load, trace}]`: nothing where everything fits. `to` is the place of a
 * turn with the words that lead there, `load` offers the turns that are not
 * loaded, `trace` the trace a quote was noted in. It never says that words are
 * not in the conversation, only that they were not found where it looked.
 */
export function misfits({
  over,
  reading,
  exchanges,
  total,
  asksAll = false,
  one = "session",
}) {
  const { diagnosis, partial, named } = reading;
  const out = [];
  const loaded = exchanges.length;
  const rest = total !== null && total > loaded;
  const claim = `${over.title}. ${over.why}`;
  const run = runMisfit(over, exchanges, claim);
  if (run) out.push(run);
  const { counted } = over;
  if (counted && !counted.bears) {
    out.push({
      text: `The reading finds the ${counted.subject} wrong: the reply has ${counted.text}, the user asked for `,
      to: { index: counted.index, at: "ask", text: `“${tidy(counted.asked)}”` },
      rest: ".",
    });
  }
  const { evals: missed, errors } = missedOf(diagnosis);
  if (missed.length) {
    out.push({
      text: `${inWords(missed)} failed ${one === "session" ? "in at least one turn" : "it"}, the reading found no failure.`,
    });
  }
  if (errors) {
    // What the agent did may tell of it, though it is no failure of its own.
    const told = FAILED.test(over.why);
    out.push({
      text: `${failedIn({ errors, exchanges, one })}${told ? "." : ", the reading found no failure."}`,
    });
  }
  // Known of a run or a call alone, whose words come with their reading.
  const { of = 0, left = 0, part = 0 } = reading.given ?? {};
  if (left) {
    out.push({
      text: `The AI read ${grouped(of - left)} of these ${count(of, "message")}.`,
    });
  } else if (part) {
    out.push({
      text: `The AI read ${count(part, "long message")} only in part.`,
    });
  }
  if (over.lateFrom !== null) {
    const late = exchanges.filter((one) => one.index >= over.lateFrom);
    const first = late[0].index + 1;
    const last = late.at(-1).index + 1;
    out.push({
      text: `${count(late.length, "turn")} came after the reading: `,
      to: {
        index: late[0].index,
        text: first === last ? `turn ${first}` : `turns ${first} to ${last}`,
      },
      rest: ".",
    });
  }
  if (!partial && loaded && over.failed && !over.broke) {
    const turn = diagnosis.broke_turn;
    // A recorded call is one trace of many turns: that trace is here, but none
    // of the agent's words are quoted that would tell the turn.
    const traces = named.filter((item) => item.turn === turn);
    const here = traces.some(({ traceId }) =>
      exchanges.some((item) => item.traceId === traceId),
    );
    out.push({
      text:
        turn === null || !named.length || here
          ? "The reading does not say in which turn it broke."
          : "The turn in which the reading says it broke is not stored any more.",
    });
  }
  if (partial || !loaded) return out;
  over.quotes.forEach((quote) => {
    const words = tidy(quote.text);
    if (quote.at) {
      if (!quote.exact) {
        out.push({
          text: `Quote ${quote.n} stands in the text with other punctuation.`,
        });
      }
      return;
    }
    if (quote.replaced) {
      out.push({
        text: `Quote ${quote.n} is only a value that was hidden from the AI, so it can't be looked for.`,
      });
      return;
    }
    out.push(
      rest
        ? {
            text: `Quote ${quote.n}: not found in the ${count(loaded, "turn")} loaded: `,
            quote: words,
            load: !asksAll,
          }
        : {
            text: `Quote ${quote.n} could not be marked in the text: `,
            quote: words,
            trace: quote.away,
          },
    );
  });
  return out;
}

/** Whether it broke, by the newest word there is: nothing did, or nobody knows,
 * once a person found the reading wrong and named no turn. */
function isBroken({ over, reading }) {
  const newest = reading.verdicts[0] ?? null;
  const quiet = isQuiet(newest, reading.diagnosis.broke_turn ?? null);
  return over.failed && (!quiet || isPlaced(newest));
}

/** The user's first message says the same in the same words and stands beside
 * it in two columns: once is enough. */
export const isEchoed = (diagnosis, exchanges) =>
  same(
    wantedOf(diagnosis),
    exchanges[0]?.messages.find((one) => one.role === "user")?.text,
  );

/** How it ended and how the user took it: `{row, more}`, `more` in the
 * reading's own longer words, or null. One single message with nothing after
 * the break can't show how anybody took it. */
export function endingsOf({ over, reading, labels, exchanges, whole }) {
  const { diagnosis, outcome } = reading;
  const users = exchanges.filter((one) =>
    one.messages.some((message) => message.role === "user"),
  );
  const at = over.broke?.index ?? null;
  const after = at === null || users.some((one) => one.index > at);
  const lone = whole && users.length < 2 && !after;
  const took = lone ? { text: "", more: "" } : reactionOf(diagnosis);
  const broken = isBroken({ over, reading });
  const row = (reaction) => {
    const end = endingOf({
      diagnosis,
      outcome,
      labels,
      title: over.title,
      reaction,
    });
    return end && { ...end, even: end.even && broken };
  };
  return { row: row(took.text), more: took.more ? row(took.more) : null };
}

// ---- Evals ----

// A result as the Evals tab colours it: a share of 0.7 and more passes, one
// under 0.3 fails, and between the two it judges nothing.
const PASSES = 70;
const FAILS = 30;
/** Whether a result of one turn, as it is written there, says pass (true) or
 * fail (false); null where it says neither. */
export function judged(result) {
  const text = String(result ?? "").trim();
  if (/^pass(ed)?$/i.test(text)) return true;
  if (/^fail(ed)?$/i.test(text)) return false;
  const share = /^(\d+(?:\.\d+)?)%$/.exec(text);
  if (!share) return null;
  const value = Number(share[1]);
  if (value >= PASSES) return true;
  return value < FAILS ? false : null;
}

/** The results of the whole session, from the pages the Evals tab reads and as
 * it reads them: `[{name, passed, score, label, reason, state}]`. `score` and
 * `label` are what it answered; `state` says why there is no answer, null where
 * there is one or nobody knows. `asked`: it answers a question. */
export function sessionResults(pages) {
  return (pages ?? [])
    .flatMap((page) => page?.items ?? [])
    .map((item) => {
      const detail = item.detail ?? {};
      const read = readSessionEval(item);
      const name = item.eval_name || "Eval";
      const reason = Boolean(item.reason);
      const state = read.lifecycle ?? (read.errored ? "errored" : null);
      if (state) {
        return { name, passed: null, score: null, label: "", reason, state };
      }
      const label = read.label ?? "";
      if (item.asked) {
        // Its score only says which answer it is, so it judges only where the
        // question names the one that is bad.
        const bad = item.asked.problem_answer;
        const passed = label && bad ? label !== bad : null;
        return { name, passed, score: null, label, reason, state, asked: true };
      }
      const score = read.score ?? detail.output_float ?? null;
      // The store has 1 and 0 for it.
      const verdict = detail.output_bool ?? null;
      let passed = verdict === null ? null : Boolean(verdict);
      if (passed === null && typeof score === "number") {
        passed = judged(`${score * 100}%`);
      }
      passed ??= judged(label);
      return { name, passed, score, label, reason, state };
    });
}

// The same words once, and how often: every result counts, as in the tab.
function tally(list) {
  const times = new Map();
  list.forEach((words) => times.set(words, (times.get(words) ?? 0) + 1));
  return [...times].map(([words, n]) =>
    n > 1 ? `${words} (${n} times)` : words,
  );
}

const isComing = ({ state }) => state === "pending" || state === "running";
// Results without a pass or a fail are named with their answer; where there
// are more of them than this the tab has the others.
const MOST_NAMED = 3;
const HAPPENED = [
  ["errored", "ended in an error"],
  ["timed_out", "timed out"],
  ["skipped", "was skipped", "were skipped"],
  ["running", "still running"],
  ["pending", "queued"],
];
// "Was it resolved? No." and "Reason: Refund."
const answerOf = (v) =>
  v.asked && !v.name.endsWith("?") ? `${v.name}: ${v.label}` : scored(v);
// What is said of the results of the whole session that judge nothing.
function unjudged(results, one) {
  const rest = results.filter((v) => !v.state);
  const answered = rest.filter((v) => Number.isFinite(v.score) || v.label);
  const bare = rest.filter((v) => !answered.includes(v));
  const said = tally(answered.map(answerOf)).map((words) => `${words}.`);
  const more = said.length - MOST_NAMED;
  return [
    ...said.slice(0, MOST_NAMED),
    more > 0 &&
      `${more} more ${more === 1 ? "answer is" : "answers are"} in the Evals tab.`,
    bare.length > 0 &&
      `${bare.length} of the whole ${one} gave ${bare.every((v) => v.reason) ? "a reason but " : ""}no score.`,
    ...HAPPENED.map(([state, was, were = was]) => {
      const n = results.filter((v) => v.state === state).length;
      return n > 0 && `${n} ${n === 1 ? was : were}.`;
    }),
  ];
}

// The results stored with a reading. Those of a session are of its traces, put
// together: passed where all of them passed, the mean score, the label most of
// them have. In which turns they ran is not stored, so nothing is said of the
// one that broke. A run or a call is one trace, and they are of all of it.
function storedRow({ over, reading, one }) {
  const { evals } = reading.diagnosis;
  if (!evals.length) return null;
  const many = one === "session";
  const failed = evals.filter((v) => v.passed === false).map((v) => v.name);
  const passed = evals.filter((v) => v.passed === true).map((v) => v.name);
  const others = evals.filter((v) => typeof v.passed !== "boolean");
  const often = (v) => {
    if (!many) return "";
    if (Number.isFinite(v.score)) return " on average";
    return v.label ? " most often" : "";
  };
  const ran = passed.length > 1 ? "they ran" : "it ran";
  const text = [
    failed.length > 0 &&
      `${inWords(failed)} failed${many ? " in at least one turn" : ""}.`,
    passed.length > 0 &&
      (many
        ? `${inWords(passed)} passed where ${ran}.`
        : `${count(passed.length, "eval")} of the whole ${one} passed.`),
    ...others.map((v) => `${scored(v)}${often(v)}.`),
  ].filter(Boolean);
  return {
    missed:
      !many &&
      isBroken({ over, reading }) &&
      passed.length > 0 &&
      passed.length === evals.length,
    text: text.join(" "),
  };
}

/**
 * What evals say in one row: `{missed, text}` or null. `missed`: it broke, by
 * the reading, and no eval found that, which is said only where all of them
 * gave a result and one of them judged the turn that broke or the whole
 * session. `isAll`: every result there is stands in `exchanges` and `session`.
 * `isUnread`: nobody has read those of the whole session. Then only what failed
 * already is said, for the others may change the rest.
 */
export function evalsRow({
  over,
  reading,
  exchanges,
  session: results,
  isAll = true,
  isUnread = false,
  one = "session",
}) {
  const turns = exchanges.flatMap((exchange) =>
    exchange.evals.map(({ name, result }) => ({
      name,
      index: exchange.index,
      passed: judged(result),
    })),
  );
  // Until those are there, and for a run or a call, which has no list of its
  // own: what was stored with the reading.
  const isStored = !turns.length && results.every(isComing);
  const said = isStored ? reading.diagnosis.evals : [...turns, ...results];
  const failed = said.filter((v) => v.passed === false);
  if (isUnread && !failed.length) return null;
  if (isStored) {
    const stored = storedRow({ over, reading, one });
    if (!results.length) return stored;
    const text = [stored?.text, ...unjudged(results, one)];
    return { missed: false, text: text.filter(Boolean).join(" ") };
  }
  const good = turns.filter((v) => v.passed);
  const whole = results.filter((v) => v.passed);
  const mute = results.filter((v) => v.passed === null);
  const open = turns.filter((v) => v.passed === null);
  const at = [...new Set(good.map((v) => v.index + 1))];
  const text = [
    failed.length > 0 && `${inWords(tally(failed.map((v) => v.name)))} failed.`,
    good.length > 0 &&
      `${good.length} passed, in ${at.length === 1 ? `turn ${at[0]}` : `${at.length} turns`}.`,
    open.length > 0 && `${open.length} gave no clear result.`,
    whole.length > 0 &&
      `${count(whole.length, "eval")} of the whole ${one} passed.`,
    ...unjudged(mute, one),
  ].filter(Boolean);
  const saw = whole.length > 0 || good.some((v) => v.index === over.brokeAt);
  return {
    missed:
      isBroken({ over, reading }) &&
      isAll &&
      saw &&
      !failed.length &&
      !mute.length &&
      !open.length,
    text: text.join(" "),
  };
}
