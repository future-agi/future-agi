import {
  askName,
  changeOf,
  countWords,
  eventById,
  explainedTopic,
  formatWhen,
  leadEventId,
  metricLabel,
  timeOf,
} from "./whyApi";

// What runs do differently with the leading change: the pure readers that
// turn the snapshot's `behaviour` part, and its flip counts and example pair
// when it has them, into what the section draws. Every field may be missing
// or null; a part with nothing well formed in it is left out, never filled
// in with made-up numbers or a made-up conversation.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);
const isObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

/** Rows shown at rest; the rest sit behind "+n more". */
export const VISIBLE_ROWS = 3;
/** Words at rest in the rows, the path and the flip bar together. */
export const WORD_CAP = 35;
/** Words a row label or a step shows before it is cut. */
export const LABEL_WORDS = 3;
/** The words of the button that opens a path folded for the word cap. */
export const PATH_TOGGLE = "Top path";

// ---------------------------------------------------------------- section

const TITLE = Object.freeze({
  AGENT: "What the agent does differently",
  EVAL: "What the new eval does differently",
  REQUESTS: "How new requests differ",
  RUNS: "What runs do differently",
});

/**
 * The section's title, and whether it starts folded to its title row, from
 * what kind of change the verdict found: two changes at once, a new eval, a
 * new mix of requests (folded, it has the least room for words) or a change
 * to the agent. Null for normal ups and downs and for a verdict that names
 * no kind of change: the section is not drawn then.
 */
export function sectionOf(result) {
  const kind = result?.verdict?.kind;
  const family = result?.family;
  if (kind === "noise" || family === "noise") return null;
  if (kind === "overlap") return { title: TITLE.RUNS, folded: false };
  if (family === "measurement") return { title: TITLE.EVAL, folded: false };
  if (family === "users") return { title: TITLE.REQUESTS, folded: true };
  if (family === "agent") return { title: TITLE.AGENT, folded: false };
  return null;
}

/**
 * Whether the verdict is one the flip bar and the example pair belong to: a
 * single cause that is a change to the agent or a new eval.
 */
export const showsPairs = (result) =>
  result?.verdict?.kind === "cause" &&
  (result?.family === "agent" || result?.family === "measurement");

// ---------------------------------------------------------------- words

/**
 * At most `words` words of `text`, with "…" when it was cut: "Calls to the
 * refund lookup" reads "Calls to the…". The full text goes in a tooltip.
 */
export function shortText(text, words = LABEL_WORDS) {
  const parts = String(text ?? "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  const kept = parts.slice(0, words).join(" ");
  return parts.length > words ? `${kept}…` : kept;
}

export const moreText = (hidden) => `+${hidden} more`;

// A version at the end of a side's name: "v2.4" in "support-agent system
// prompt v2.4".
const SIDE_VERSION = /\s(v?\d+(?:\.\d+)+[a-z]?|v\d+)$/i;

/**
 * A path side's name as its row writes it: a long prompt name by its
 * version, as the strip names it ("Prompt v2.4" for "support-agent system
 * prompt v2.4"), any other long name cut to its first words.
 */
export function sideName(label) {
  const text = String(label ?? "").trim();
  if (text.split(/\s+/).length <= LABEL_WORDS) return text;
  const version = SIDE_VERSION.exec(text);
  if (version && /prompt/i.test(text)) return `Prompt ${version[1]}`;
  return shortText(text);
}

// ---------------------------------------------------------------- rows

// The side labels when the snapshot names neither: the runs without the
// change and the runs with it, on the same days.
const SIDE_FALLBACK = { a: "Without it", b: "With it" };

// Why a run that tried has no rows and no path, in a few words.
const REASON_TEXT = {
  too_few_traces: "Too few runs on the same days",
  no_same_days: "No day had runs on both sides",
  not_found: "The changed version is no longer there",
  unavailable: "Traces could not be read",
};
const NOTHING_TO_COMPARE = "No runs to compare";
// Runs on both sides, but nothing they do moved clearly.
const NO_CLEAR_DIFFERENCE = "Nothing the runs do moved clearly";

function rowOf(row) {
  if (!isObject(row) || !isText(row.label)) return null;
  const a = isNumber(row.a) ? row.a : null;
  const b = isNumber(row.b) ? row.b : null;
  if (a === null && b === null) return null;
  return {
    key: isText(row.key) ? row.key : row.label,
    label: row.label,
    a,
    b,
    // Shares are already in percent; per-run counts and tokens are plain
    // numbers named by their label, and a per-run count says so in its
    // tooltip.
    unit: row.unit === "%" ? "%" : "",
    per: row.unit === "per run",
    change: isNumber(row.change) ? row.change : null,
  };
}

/**
 * A row's full name for its tooltip: the label, with "calls per run" for a
 * tool and "per run" for any other per-run count.
 */
export function rowTitle(row) {
  if (!row.per) return row.label;
  return String(row.key).startsWith("tool:")
    ? `${row.label}, calls per run`
    : `${row.label} per run`;
}

const size = (row) => (row.change === null ? -1 : Math.abs(row.change));

/**
 * The smallest standardised change the coloured row may have: a small effect
 * by the usual rule of thumb. Below it every row is a trivial difference
 * ("0 → 0.01 calls per run" on thousands of runs) and none is coloured.
 */
export const HOT_FLOOR = 0.2;

// Both sides known and written alike, at the most decimals a row gets.
function readsSame(row) {
  if (!isNumber(row.a) || !isNumber(row.b)) return false;
  const { a, b } = rowValues(row);
  return a === b;
}

/**
 * The rows, largest standardised change first (rows with none last, ties in
 * the snapshot's order). The first is the one coloured row (`hot`), so it is
 * always among the rows shown at rest; when no row changed by at least
 * HOT_FLOOR no row is.
 */
export function rowsOf(rows) {
  const kept = (Array.isArray(rows) ? rows : [])
    .map(rowOf)
    .filter(Boolean)
    // A row whose two sides read the same ("LLM calls 1 → 1") says nothing
    // the agent does differently.
    .filter((row) => !readsSame(row))
    .map((row, index) => ({ row, index }))
    .sort((x, y) => size(y.row) - size(x.row) || x.index - y.index)
    .map(({ row }) => ({ ...row, hot: false }));
  if (kept.length && size(kept[0]) >= HOT_FLOOR) kept[0].hot = true;
  return kept;
}

// The most decimals a row's values get, so two values that differ can still
// read differently.
const MAX_DIGITS = 3;

// The decimals a value is written with on its own: a per-run count under 1
// keeps two, anything else under 10 one, the rest none.
function baseDigits(value, unit) {
  const size = Math.abs(value);
  if (unit !== "%" && size > 0 && size < 1) return 2;
  return size < 10 ? 1 : 0;
}

// The fewest of those decimals the value needs: 4 needs none, 9.1 one. A
// value too small to show at them keeps them all, so it reads "<0.01".
function neededDigits(value, unit) {
  const base = baseDigits(value, unit);
  const rounded = Number(value.toFixed(base));
  if (rounded === 0) return value === 0 ? 0 : base;
  let digits = 0;
  while (digits < base && Number(rounded.toFixed(digits)) !== rounded) {
    digits += 1;
  }
  return digits;
}

// One side at the row's decimals: "–" for none, "0" for an exact zero, and
// "<0.01" for a value above zero too small to show.
function written(value, unit, digits) {
  if (!isNumber(value)) return "–";
  const suffix = unit === "%" ? "%" : "";
  if (value === 0) return `0${suffix}`;
  if (Number(value.toFixed(digits)) === 0) {
    return `<${(10 ** -digits).toFixed(digits)}${suffix}`;
  }
  const text = value.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return `${text}${suffix}`;
}

/**
 * Both sides' values as the row writes them, with one number of decimals
 * for the row: the more of the two sides' ("9.1 → 12.4", "0.92 → 1.40").
 * Two values that differ never read the same: "12.2 → 12.4", not "12 → 12".
 */
export function rowValues(row) {
  const unit = row?.unit;
  const sides = [row?.a, row?.b];
  const known = sides.filter(isNumber);
  let digits = Math.max(0, ...known.map((v) => neededDigits(v, unit)));
  let [a, b] = sides.map((v) => written(v, unit, digits));
  const differ = known.length === 2 && row.a !== row.b;
  while (differ && a === b && digits < MAX_DIGITS) {
    digits += 1;
    [a, b] = sides.map((v) => written(v, unit, digits));
  }
  return { a, b };
}

/**
 * "0.92 → 0.04", "2.1% → 2.3%", "– → 121" for a side with no value. On a new
 * mix of requests (`groups`) the two sides are groups, not before and after:
 * "0.92 vs 0.04".
 */
export function pairText(row, groups = false) {
  const { a, b } = rowValues(row);
  return `${a}${groups ? " vs " : " → "}${b}`;
}

/**
 * The value pair as the row shows it: `pairText` with a per-run count's unit
 * on its last value ("0.92 → 0.04/run"), so a count is never read as a share
 * or a total. A share already carries "%" and a mean per call names its unit
 * in its label ("Tokens per call"). The unit adds no word.
 */
export function valueText(row, groups = false) {
  const text = pairText(row, groups);
  return row?.per && isNumber(row.b) ? `${text}/run` : text;
}

/**
 * Where a row's two dots sit on its own scale, in percent of the track:
 * shares on 0–100, anything else on 0 to a little past the larger side.
 * Null when a side has no value.
 */
export function dumbbellOf(row) {
  if (!isNumber(row?.a) || !isNumber(row?.b)) return null;
  const top =
    row.unit === "%" ? 100 : Math.max(Math.abs(row.a), Math.abs(row.b)) * 1.15;
  const at = (value) =>
    top > 0 ? Math.min(Math.max((value / top) * 100, 0), 100) : 0;
  return { from: at(row.a), to: at(row.b) };
}

/**
 * The colour of the one coloured row: the failure colour when the metric got
 * worse, the success colour when it got better, and no hue when the metric
 * has no better side.
 */
export const hotColor = (worse) =>
  worse === true
    ? "status.danger.solid"
    : worse === false
      ? "status.success.solid"
      : "text.primary";

// ---------------------------------------------------------------- path

function sideOf(side) {
  if (!isObject(side) || !Array.isArray(side.steps)) return null;
  const steps = side.steps.filter(isObject).map((step) => ({
    name: isText(step.name) ? step.name : "Unnamed step",
    ghost: step.ghost === true,
    // The median time of a step the side takes; a ghost has none.
    ms:
      step.ghost !== true && isNumber(step.ms) && step.ms > 0 ? step.ms : null,
  }));
  if (!steps.some((step) => !step.ghost)) return null;
  return {
    steps,
    share: isNumber(side.share) ? Math.min(Math.max(side.share, 0), 1) : null,
    truncated: side.truncated === true,
  };
}

/** Both sides' most common path, or null unless both have steps. */
export function pathOf(path) {
  const a = sideOf(path?.a);
  const b = sideOf(path?.b);
  return a && b ? { a, b } : null;
}

/** A side's share of its runs (0–1) as "64%", or "" with none. */
export const shareText = (share) =>
  isNumber(share) ? `${Math.round(share * 100)}%` : "";

/** A time in ms as the page writes it: "420 ms", "1.2 s", "2m 31s". */
export function msText(ms) {
  if (!isNumber(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) {
    const seconds = ms / 1000;
    return `${Number(seconds.toFixed(seconds < 10 ? 1 : 0))} s`;
  }
  const total = Math.round(ms / 1000);
  return `${Math.floor(total / 60)}m ${String(total % 60).padStart(2, "0")}s`;
}

/**
 * The index of the step a side's path ends on, the reply its runs end
 * with; -1 when the path was cut, since its last step shown is not its end.
 */
export function lastStepIndex(side) {
  if (!side || side.truncated) return -1;
  for (let index = side.steps.length - 1; index >= 0; index -= 1) {
    if (!side.steps[index].ghost) return index;
  }
  return -1;
}

// Only where the runs with the change end, not that they failed there.
const FAILING_STEP = "last step of runs with the change";

/**
 * A step pill's full name for its tooltip: the name, "not called" for a
 * ghost, the median time when the snapshot has one, and, for the step the
 * runs with the change end on when they went worse (`failing`), that it is
 * their last step.
 */
export function stepTip(step, failing = false) {
  if (step.ghost) return `${step.name} · not called`;
  const time = msText(step.ms);
  return [step.name, time && `median ${time}`, failing && FAILING_STEP]
    .filter(Boolean)
    .join(" · ");
}

/** A step pill's name for a screen reader. */
export function stepLabel(step, failing = false) {
  if (step.ghost) return `${step.name}, not called`;
  return failing ? `${step.name}, ${FAILING_STEP}` : step.name;
}

// ---------------------------------------------------------------- model

/**
 * The behaviour part as the section draws it: `{ sides: {a, b}, rows, path,
 * reason, groups }`, where `reason` is the few words shown when there are
 * neither rows nor a path, and `groups` is true on a new mix of requests,
 * whose two sides are groups rather than before and after. Null when the
 * snapshot has no behaviour part, or found no change to read it on: there is
 * nothing to say then.
 */
export function behaviourOf(result) {
  const behaviour = result?.behaviour;
  if (!isObject(behaviour) || behaviour.reason === "no_lead") return null;
  const summary = isObject(behaviour.summary) ? behaviour.summary : null;
  const sides = {
    a: isText(summary?.a?.label) ? summary.a.label : SIDE_FALLBACK.a,
    b: isText(summary?.b?.label) ? summary.b.label : SIDE_FALLBACK.b,
  };
  const read = rowsOf(summary?.rows);
  // Rows of which none moved by a small effect or more (none is coloured)
  // say nothing the agent does differently: they are left out, so the
  // section leads with its path, its pairs and its example.
  const rows = read.some((row) => row.hot) ? read : [];
  const quiet = read.length > 0 && rows.length === 0;
  const path = pathOf(summary?.path);
  // A topic's release is read from its own sessions only: its part holds
  // matched pairs and no rows or path, and no reason for them is owed.
  const pairsOnly =
    !rows.length &&
    !path &&
    !summary?.reason &&
    !behaviour.reason &&
    (isObject(summary?.flips) || isObject(summary?.example_pair));
  if (pairsOnly) return null;
  const why =
    REASON_TEXT[summary?.reason] ??
    REASON_TEXT[behaviour.reason] ??
    (quiet ? NO_CLEAR_DIFFERENCE : NOTHING_TO_COMPARE);
  return {
    sides,
    rows,
    path,
    reason: rows.length || path ? null : why,
    groups: result?.family === "users",
  };
}

// What a behaviour row's measure did, as a story chip says it, by which way
// it moved: "More refund.create calls", "Fewer errors". Null for a row the
// chip has no words for.
function movedWords(row, up) {
  const more = up ? "More" : "Fewer";
  if (String(row.key).startsWith("tool:")) return `${more} ${row.label} calls`;
  if (row.key === "llm_calls") return `${more} LLM calls`;
  if (row.key === "spans") return `${more} spans`;
  if (row.key === "output_tokens") return `${more} output tokens`;
  if (row.key === "errored_runs") return `${more} errors`;
  return null;
}

/**
 * The story's own question for Ask, from the coloured behaviour row, the
 * measure the runs with the change moved most on, as the design's first
 * chip asks the story's own check ("Said done while tool pending?"):
 * `{ key, label, question }`, its label at most six words ("More
 * refund.create calls with Prompt v2.4?") and its full question for Ask.
 * Null unless the agent changed and a row is coloured.
 */
export function behaviourQuestion(explanation) {
  const result = explanation?.result;
  if (result?.family !== "agent" || result?.verdict?.kind !== "cause") {
    return null;
  }
  const row = behaviourOf(result)?.rows.find((item) => item.hot);
  const name = askName(eventById(result, leadEventId(result)));
  if (!row || !isText(name) || !isNumber(row.a) || !isNumber(row.b)) {
    return null;
  }
  const words = movedWords(row, row.b > row.a);
  if (!words) return null;
  return {
    key: "behaviour",
    label: `${words} with ${name}?`,
    question: `Why do runs with ${name} have ${words.toLowerCase()} than runs without it?`,
  };
}

/**
 * The Ask row's chips: the story's own question first where the behaviour
 * rows give one, in place of the general "Did replies change after …?",
 * then the others, three at most.
 */
export function storyQuestions(questions, story) {
  const list = Array.isArray(questions) ? questions : [];
  if (!story) return list.slice(0, 3);
  return [story, ...list.filter((item) => item.key !== "cause")].slice(0, 3);
}

/** The words the rows and "+n more" show at rest. */
export function restingRowWords(rows, groups = false) {
  const shown = rows.slice(0, VISIBLE_ROWS);
  const hidden = rows.length - shown.length;
  const words = shown.reduce(
    (total, row) =>
      total +
      countWords(shortText(row.label)) +
      countWords(valueText(row, groups)),
    0,
  );
  return words + (hidden > 0 ? countWords(moreText(hidden)) : 0);
}

/** The words both path rows show. */
export function pathWords(path, sides) {
  if (!path) return 0;
  return ["a", "b"].reduce(
    (total, key) =>
      total +
      countWords(shortText(sides[key])) +
      countWords(shareText(path[key].share)) +
      path[key].steps.reduce(
        (sum, step) => sum + countWords(shortText(step.name)),
        0,
      ),
    0,
  );
}

/**
 * Whether the path starts folded behind PATH_TOGGLE, so the rows, the path
 * and `extra` (the flip bar's words, when it is drawn) stay within WORD_CAP
 * words at rest. The path is the part that folds: the rows alone stay well
 * under the cap (three labels of at most three words, three value pairs, "vs"
 * adding a word each on a new mix of requests, and "+n more"), and with the
 * flip bar and PATH_TOGGLE they still fit.
 */
export function foldPath(model, extra = 0) {
  if (!model?.path) return false;
  const rows = restingRowWords(model.rows, model.groups === true);
  return rows + pathWords(model.path, model.sides) + extra > WORD_CAP;
}

// ---------------------------------------------------------------- pairs

function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : null;
}

// A matched-pairs part of the snapshot: where the behaviour stage keeps it,
// in `behaviour.summary`, or else on the result itself, where older
// snapshots may have it.
function pairsPart(result, key) {
  const summary = result?.behaviour?.summary;
  const nested = isObject(summary) ? summary[key] : null;
  return isObject(nested) ? nested : result?.[key];
}

/**
 * The flip counts of matched pairs, from `behaviour.summary.flips` (or
 * `result.flips`) `= { worse, better, same, matched_on }`: `{ pairs, worse,
 * better, same, matchedOn }`, with `pairs` their sum. Null unless all three
 * counts are whole and not all zero.
 */
export function flipsOf(result) {
  const flips = pairsPart(result, "flips");
  if (!isObject(flips)) return null;
  const worse = count(flips.worse);
  const better = count(flips.better);
  const same = count(flips.same);
  if (worse === null || better === null || same === null) return null;
  const pairs = worse + better + same;
  if (pairs === 0) return null;
  return {
    pairs,
    worse,
    better,
    same,
    matchedOn: isText(flips.matched_on) ? flips.matched_on : "",
  };
}

// A version's own word at the end of its label: "v3" from "Tone v3", else
// the label.
function versionWord(label) {
  const text = label.trim();
  const tail = /\s(v\d+(?:\.\d+)*)$/i.exec(text);
  return tail ? tail[1] : text;
}

/**
 * When the eval changed how the number is measured, the flip counts of its
 * finished re-score (`explanation.rescore.flips`), as flipsOf gives them: the
 * same runs scored by both versions, worse when only the new version fails
 * one. Null for any other verdict, until the re-score is done, or for an eval
 * with no verdict to flip.
 */
export function rescoreFlipsOf(result, explanation) {
  const changed =
    result?.verdict?.kind === "eval_changed" &&
    result?.family === "measurement";
  const rescore = explanation?.rescore;
  if (!changed || !isObject(rescore) || rescore.status !== "completed") {
    return null;
  }
  const flips = flipsOf({ flips: rescore.flips });
  if (!flips) return null;
  // What was re-scored, in the re-score's own word ("traces", as its sign
  // test and grid say), and the two versions the heading names.
  const named = {};
  if (isText(rescore.unit)) named.noun = rescore.unit.trim();
  const oldLabel = rescore.old?.label;
  const newLabel = rescore.new?.label;
  if (isText(oldLabel) && isText(newLabel)) {
    named.versions = [versionWord(oldLabel), versionWord(newLabel)];
  }
  return { ...flips, ...named };
}

/**
 * The flip bar's parts in legend order, each with the word after its count
 * in the legend ("165 same") and in the bar's name for a screen reader
 * ("165 unchanged").
 */
export const FLIP_PARTS = Object.freeze([
  { key: "worse", word: "worse", spoken: "worse" },
  { key: "better", word: "better", spoken: "better" },
  { key: "same", word: "same", spoken: "unchanged" },
]);

/**
 * What the flip bar's ⓘ says: what the pairs were matched on, and what worse
 * and better mean for them. Two runs of a pair are two different runs, so a
 * pair went worse when the side with the change failed; a new eval scored the
 * same runs twice, so worse is a run only the new eval fails.
 */
export function flipTip(flips, measurement = false) {
  const meaning = measurement
    ? "Worse: fails only under the new eval. Better: fails only under the old one."
    : "Worse: the new side failed. Better: the old side failed.";
  const matched = isText(flips?.matchedOn)
    ? `Matched on ${flips.matchedOn}.`
    : "";
  return [matched, meaning].filter(Boolean).join(" ");
}

/** A whole count as the flip bar writes it: "1,200". */
export const countText = (n) => n.toLocaleString("en-US");

/**
 * The flip bar's heading: "200 matched pairs", or for a new eval, whose same
 * runs were scored twice, "400 traces re-scored · v3 vs v4" as the design
 * names the versions, in the re-score's own word for what it scored; "200
 * runs re-scored with both versions" when the flips name neither.
 */
export function flipHeading(flips, measurement = false) {
  const n = countText(flips.pairs);
  if (!measurement) return `${n} matched pairs`;
  const noun = isText(flips.noun) ? flips.noun : "runs";
  if (Array.isArray(flips.versions) && flips.versions.length === 2) {
    return `${n} ${noun} re-scored · ${flips.versions.join(" vs ")}`;
  }
  return `${n} ${noun} re-scored with both versions`;
}

/**
 * The words the flip bar shows at rest: its heading, and a count and a word
 * for each part above zero. 0 with no flip counts.
 */
export function flipWords(flips, measurement = false) {
  if (!flips) return 0;
  return FLIP_PARTS.filter((part) => flips[part.key] > 0).reduce(
    (total, part) =>
      total + countWords(`${countText(flips[part.key])} ${part.word}`),
    countWords(flipHeading(flips, measurement)),
  );
}

/** The role's word in a transcript; an unknown role shows no word. */
export const ROLE_WORD = {
  user: "User",
  assistant: "Agent",
  tool: "Tool reply",
};
// Turns shown per side of the example.
export const MAX_TURNS = 6;

// A turn's speaker. `userWord` names the person in the project's words
// ("Customer", "Caller", "Developer") when the pair says who they are.
function roleWord(role, userWord) {
  if (role === "user" && userWord) return userWord;
  return ROLE_WORD[role] ?? "";
}

function exampleSide(side, userWord = "") {
  if (!isObject(side) || !Array.isArray(side.turns)) return null;
  const turns = side.turns
    .filter((turn) => isObject(turn) && isText(turn.text))
    .slice(0, MAX_TURNS)
    .map((turn) => ({
      role: roleWord(turn.role, userWord),
      text: turn.text,
      differs: turn.differs === true,
    }));
  if (!turns.length) return null;
  return {
    label: isText(side.label) ? side.label : "",
    traceId: isText(side.trace_id) ? side.trace_id : "",
    turns,
    // The tools its whole session called; a topic's pair names them.
    tools: Array.isArray(side.tools) ? side.tools.filter(isText) : [],
  };
}

/**
 * One matched pair, from `behaviour.summary.example_pair` (or
 * `result.example_pair`) `= { before: { label, trace_id, turns: [{ role,
 * text, differs }] }, after: {…} }`: `{ before, after }`, each `{ label,
 * traceId, turns }`, or null unless both sides have a turn with text. The
 * pair is one that went worse, so `after` is the run that failed. A topic's
 * pair names its person (`user_word`), which the user's turns read as.
 */
export function examplePairOf(result) {
  const pair = pairsPart(result, "example_pair");
  if (!isObject(pair)) return null;
  const userWord = isText(pair.user_word) ? pair.user_word.trim() : "";
  const before = exampleSide(pair.before, userWord);
  const after = exampleSide(pair.after, userWord);
  return before && after ? { before, after } : null;
}

// ---------------------------------------------------------------- traces

/** Spans read from each trace of the pair, and rows the trace view shows. */
export const MAX_TRACE_SPANS = 200;
export const MAX_TRACE_ROWS = 8;
// What two lined-up spans are compared on, each named as a row shows it and
// read from the span's own field or the first of its attributes that holds
// a value: the model, the prompt version, the release, and a voice agent's
// speech models. A row shows at most MAX_DIFFS differences.
const TRACE_ATTRS = [
  { key: "model", field: "model" },
  {
    key: "prompt_version",
    attributes: ["llm.prompt_template.version", "prompt_version"],
  },
  { key: "agent.version", attributes: ["service.version", "agent.version"] },
  { key: "stt.model", attributes: ["gen_ai.voice.stt.model", "stt.model"] },
  { key: "tts.model", attributes: ["gen_ai.voice.tts.model", "tts.model"] },
];
const MAX_DIFFS = 2;

const attrText = (value) =>
  isText(value) || isNumber(value) ? String(value).trim() : null;

// A span's value of one compared attribute, or null when it has none.
function traceAttr(span, { field, attributes = [] }) {
  if (field) return attrText(span[field]);
  const sources = [span.span_attributes, span.resource_attributes];
  for (const key of attributes) {
    for (const source of sources) {
      const value = isObject(source) ? attrText(source[key]) : null;
      if (value) return value;
    }
  }
  return null;
}
// Two lined-up spans, one of which took over this many times as long as the
// other, never fold away, so the shared time scale still shows the gap.
const SAME_TIME_RATIO = 2;

function traceSpan(span, depth, index) {
  const ms = [span.latency_ms, span.latency].find(isNumber);
  const attrs = {};
  TRACE_ATTRS.forEach((attr) => {
    const value = traceAttr(span, attr);
    if (value) attrs[attr.key] = value;
  });
  return {
    id: isText(span.id) ? span.id : `span-${index}`,
    name: isText(span.name) ? span.name : "Unnamed step",
    kind: isText(span.observation_type)
      ? span.observation_type.toLowerCase()
      : "unknown",
    depth,
    ms: ms !== undefined && ms >= 0 ? ms : null,
    error: span.status === "ERROR",
    attrs,
  };
}

/**
 * A trace's span tree, as the trace detail read returns it
 * (`observation_spans: [{ observation_span, children }]`), as a list in tree
 * order: `{ id, name, kind, depth, ms, error, attrs }`, at most
 * MAX_TRACE_SPANS.
 */
export function traceSpans(detail) {
  const spans = [];
  const walk = (entries, depth) => {
    if (!Array.isArray(entries)) return;
    for (const entry of entries) {
      if (spans.length >= MAX_TRACE_SPANS) return;
      const span = isObject(entry?.observation_span)
        ? entry.observation_span
        : null;
      if (span) spans.push(traceSpan(span, depth, spans.length));
      walk(entry?.children, depth + 1);
    }
  };
  walk(detail?.observation_spans, 0);
  return spans;
}

function diffsOf(a, b) {
  const keys = new Set([...Object.keys(a.attrs), ...Object.keys(b.attrs)]);
  return [...keys]
    .filter((key) => a.attrs[key] !== b.attrs[key])
    .slice(0, MAX_DIFFS)
    .map((key) => ({ key, a: a.attrs[key] ?? "–", b: b.attrs[key] ?? "–" }));
}

// Whether two spans' times differ by more than SAME_TIME_RATIO. A span with
// no time, or 0 ms, has none to compare.
function timesDiffer(a, b) {
  if (!(a.ms > 0) || !(b.ms > 0)) return false;
  return Math.max(a.ms, b.ms) > SAME_TIME_RATIO * Math.min(a.ms, b.ms);
}

// Both lists' spans in order, matched on the longest common run of names:
// `{ a, b }`, one of them null for a span only one side has.
function lineUp(a, b) {
  const common = a.map(() => new Array(b.length + 1).fill(0));
  common.push(new Array(b.length + 1).fill(0));
  for (let x = a.length - 1; x >= 0; x -= 1) {
    for (let y = b.length - 1; y >= 0; y -= 1) {
      common[x][y] =
        a[x].name === b[y].name
          ? common[x + 1][y + 1] + 1
          : Math.max(common[x + 1][y], common[x][y + 1]);
    }
  }
  const lined = [];
  let x = 0;
  let y = 0;
  while (x < a.length || y < b.length) {
    if (x < a.length && y < b.length && a[x].name === b[y].name) {
      lined.push({ a: a[x], b: b[y] });
      x += 1;
      y += 1;
    } else if (
      y < b.length &&
      (x >= a.length || common[x][y + 1] >= common[x + 1][y])
    ) {
      lined.push({ a: null, b: b[y] });
      y += 1;
    } else {
      lined.push({ a: a[x], b: null });
      x += 1;
    }
  }
  return lined;
}

/**
 * Two traces' spans lined up by the longest common run of span names. A row
 * is `{ a, b, diffs, same }`, with `a` or `b` null for a span only one side
 * has (a ghost on the other side), `diffs` the compared attributes that
 * differ (at most MAX_DIFFS) and `same` for two spans with nothing to tell
 * apart: no difference, no error and times within SAME_TIME_RATIO of each
 * other. Two or more `same` rows in a row fold into one `{ folded: n, depth }`
 * row.
 */
export function alignSpans(a = [], b = []) {
  const rows = [];
  let run = [];
  const flush = () => {
    if (run.length >= 2) {
      rows.push({ folded: run.length, depth: run[0].a.depth });
    } else {
      rows.push(...run);
    }
    run = [];
  };
  lineUp(a, b).forEach((pair) => {
    const both = Boolean(pair.a && pair.b);
    const diffs = both ? diffsOf(pair.a, pair.b) : [];
    const same =
      both &&
      !diffs.length &&
      !pair.a.error &&
      !pair.b.error &&
      !timesDiffer(pair.a, pair.b);
    const row = { ...pair, diffs, same };
    if (same) {
      run.push(row);
      return;
    }
    flush();
    rows.push(row);
  });
  flush();
  return rows;
}

/**
 * Whether a side of the example (`examplePairOf`) ran a span named `name`
 * in another exchange of its session: its trace is one exchange, the marked
 * turn's. True when the session's tools (a topic's pair names them) include
 * it, or a tool reply in its transcript starts with that name.
 */
export function ranElsewhere(run, name) {
  if (!isObject(run) || !isText(name)) return false;
  if (Array.isArray(run.tools) && run.tools.includes(name)) return true;
  return (run.turns ?? []).some(
    (turn) =>
      turn.role === ROLE_WORD.tool &&
      (turn.text === name || turn.text.startsWith(`${name} `)),
  );
}

/**
 * The longest time on the shared scale of both columns: the longest span
 * under a root, or the longest root when the traces have nothing under one.
 * Null with no time at all.
 */
export function traceScale(a = [], b = []) {
  const spans = [...a, ...b].filter((span) => isNumber(span.ms));
  const inner = spans.filter((span) => span.depth > 0);
  const pool = inner.length ? inner : spans;
  const longest = Math.max(0, ...pool.map((span) => span.ms));
  return longest > 0 ? longest : null;
}

// ---------------------------------------------------------------- ask

const toIso = (t) => new Date(t).toISOString();

const dayOf = (t) => formatWhen(toIso(t)).split(",")[0];

/**
 * The windows the change splits the explanation's window into, as ISO
 * pairs: `{ before, after }`, each null without an onset inside the window
 * (`after` is then the whole window). `before` is as long as `after` and
 * starts no earlier than the window. Null without a window.
 */
export function changeWindowsOf(explanation) {
  const start = timeOf(explanation?.request?.window?.start);
  const end = timeOf(explanation?.request?.window?.end);
  if (start === null || end === null || end <= start) return null;
  const result = explanation?.result;
  const onset = changeOf(result) ? timeOf(result.change.onset.t) : null;
  if (onset === null || onset <= start || onset >= end) {
    return { whole: [toIso(start), toIso(end)], before: null, after: null };
  }
  return {
    whole: [toIso(start), toIso(end)],
    before: [toIso(Math.max(start, onset - (end - onset))), toIso(onset)],
    after: [toIso(onset), toIso(end)],
  };
}

// The lanes whose changes split traces: the version or the model each ran.
const SPLIT_LANES = ["prompt", "model"];

/**
 * The leading change against the rest, `{ lane, value, label }`, for an
 * answer split by version or model; null when it is neither.
 */
export function versionSplitOf(result) {
  const event = eventById(result, leadEventId(result));
  const ref = event?.ref;
  if (!event || !SPLIT_LANES.includes(event.kind)) return null;
  if (ref === null || ref === undefined || String(ref) === "") return null;
  return {
    lane: event.kind,
    value: String(ref),
    label: isText(event.label) ? event.label : String(ref),
  };
}

// A topic's sessions as its measure counts them failing, which is how its
// matched pairs count a session as worse: "Yes" is what went wrong.
const TOPIC_FAILING = {
  resolution_rate: "Was this session left unresolved?",
  unresolved_rate: "Was this session left unresolved?",
  ended_badly: "Did this session end badly?",
  escalation_rate: "Was this session escalated to a person?",
  error_share: "Did this session hit an error?",
  negative_share: "Did the user feel negative in this session?",
  sentiment: "Did the user feel negative in this session?",
  sentiment_avg: "Did the user feel negative in this session?",
};
// The design's own question where a measure has no yes or no of its own.
const TOPIC_FALLBACK = "Did this session show the new behaviour?";

/**
 * The question asked of every trace about the behaviour the example shows
 * failing: the eval the explanation is about, or else an error, which is how
 * the matched pairs count a run as failed. A topic's sessions are asked
 * about its measure.
 */
export function failingQuestion(explanation) {
  const metric = explanation?.request?.metric;
  if (metric?.type === "topic_measure") {
    return TOPIC_FAILING[metric.id] || TOPIC_FALLBACK;
  }
  if (metric?.type === "eval_metric") {
    const label = metricLabel(explanation);
    return label
      ? `Did this trace fail ${label}?`
      : "Did this trace fail the eval?";
  }
  return "Did this trace have an error?";
}

/**
 * What the hub's Ask opens with from "See all": the explanation's scope over
 * the window after the change, a yes or no question about the failing
 * behaviour, the windows either side of the change and the split by
 * version, as the design's goAsk hands over. A topic's pairs are its own
 * sessions, scored by its own measure, so a topic's explanation hands the
 * topic over (Ask reads the sessions Topics put in it) and asks about the
 * measure. Null without a window to ask about, and for a report sample's
 * topic, which has no live topic to hand over.
 */
export function seeAllSeed(explanation) {
  const topic = explainedTopic(explanation);
  if (explanation?.request?.metric?.type === "topic_measure" && !topic) {
    return null;
  }
  const windows = changeWindowsOf(explanation);
  if (!windows) return null;
  const window = windows.after ?? windows.whole;
  const scope = explanation?.request?.scope;
  const last = timeOf(window[1]) - 1;
  const named = topic ? topic.name || "This topic" : "Whole project";
  return {
    unit: topic ? "sessions" : "traces",
    filters: Array.isArray(scope?.filters) ? scope.filters : [],
    ...(topic ? { topic } : {}),
    dateOption: "Custom",
    window,
    label: `${named} · ${dayOf(timeOf(window[0]))} – ${dayOf(last)}`,
    source: "Change explanation",
    windows: { before: windows.before, after: windows.after },
    split: versionSplitOf(explanation?.result),
    // "Yes" to "Did this trace fail …?" is what went wrong.
    problem: "Yes",
    questions: [
      { question: failingQuestion(explanation), answerType: "yes_no" },
    ],
  };
}

/** "See all 31": the runs that went worse, as the flip bar counts them. */
export const seeAllText = (worse) => `See all ${worse.toLocaleString("en-US")}`;
