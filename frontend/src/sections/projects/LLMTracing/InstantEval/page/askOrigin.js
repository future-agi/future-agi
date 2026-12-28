import { answerLabels } from "../instantEvalPayloads";

// Where a question came from, kept with its run (the start's `origin`, the
// summary's `scope.origin`): its way back, the split by version a change
// explanation asks for, what it checks (a "did it resolve?" question is
// compared with Topics' resolution rate) and its problem answer.

const VIEW_WORDS = /^From (Traces|Spans|Sessions|Users)$/;
// The explanation's own lanes, as the summary's split names them.
const SPLIT_BY = { prompt: "prompt_version", model: "model" };

/**
 * Whether a link leads to a page of this app. Browsers read "\" as "/" and
 * drop tabs and line breaks, so "/\host" or "/<tab>/host" would leave the
 * app just as "//host" does.
 */
export const inAppHref = (href) =>
  typeof href === "string" &&
  href.startsWith("/") &&
  !href.startsWith("//") &&
  ![...href].some((char) => char === "\\" || char < " ");

const inApp = inAppHref;

const text = (value, max) =>
  typeof value === "string" && value.trim()
    ? value.trim().slice(0, max)
    : undefined;

// The label of an explanation whose title was not kept with the run.
const UNTITLED_EXPLANATION = "The explanation";

/** What an explanation's run says of it: "Asked from: <its title>". */
export const askedFromWords = (label) =>
  `Asked from: ${label === UNTITLED_EXPLANATION ? "the explanation of a change" : label}`;

/**
 * The split a hand-over asks for: a change explanation's version or model
 * (`split: {lane, value, label}`), else the time of the change
 * (`windows.after`). Undefined without either.
 */
export function seedSplit(seed) {
  const split = seed?.split;
  const by = SPLIT_BY[split?.lane];
  if (by && text(split.value, 255))
    return {
      by,
      value: text(split.value, 255),
      ...(text(split.label, 200) ? { label: text(split.label, 200) } : {}),
    };
  const at = seed?.windows?.after?.[0];
  if (at && seed?.windows?.before)
    return { by: "window", at: String(at), label: "After the change" };
  return undefined;
}

// The hand-over's own question that `question` still is, word for word.
function handedQuestion(seed, question) {
  const asks = text(question?.question, 2000);
  if (!asks) return undefined;
  return seed?.questions?.find((item) => text(item?.question, 2000) === asks);
}

/**
 * The answer you want less of that a hand-over names for `question` (its own,
 * else the hand-over's `problem`, or `bad` from a change explanation), while
 * the question is still one it was handed over with. Undefined for an edited
 * or added question, which is read by its own words.
 */
function handedProblem(seed, question) {
  const handed = handedQuestion(seed, question);
  if (!handed) return undefined;
  const problem =
    text(handed.problemAnswer, 100) ||
    text(seed.problem, 100) ||
    text(seed.bad, 100);
  return answerLabels(question).includes(problem) ? problem : undefined;
}

/**
 * The questions as they are started: each one asked as it was handed over
 * carries the answer the hand-over names, saved with it when the question is
 * new. An evaluator saved before is reused as it is, whatever it names: the
 * run's origin then says it for the first question (namedProblem).
 */
export const withHandedProblem = (seed, asked) =>
  asked.map((question) => {
    const problem = handedProblem(seed, question);
    return problem ? { ...question, problemAnswer: problem } : question;
  });

/**
 * A topic's names for its question's Yes and No conversations (Track as
 * topic's), while the one question asked is still the one it was handed
 * over with: an edited question, or another beside it, is not what they
 * name.
 */
function trackNames(seed, asked) {
  const names = seed?.trackNames;
  if (!Array.isArray(names) || names.length !== 2) return undefined;
  const kept = names.map((name) => text(name, 60));
  if (!kept.every(Boolean) || asked?.length !== 1) return undefined;
  return handedQuestion(seed, asked[0]) ? kept : undefined;
}

/**
 * The origin a start keeps, from the hand-over the composer opened with:
 * a topic, a change explanation or an Observe view (its way back, as
 * `seed.back` names it), what it checks, its split and its problem answer.
 * Null with none of them. `asked`: the questions started, so the problem
 * answer and a topic's Track names go only with the question they name. A
 * hand-over's question is the composer's first: the problem answer is that
 * one's, whatever is asked beside it.
 */
export function originFromSeed(seed, asked = []) {
  if (!seed) return null;
  const back = inApp(seed.back?.href) ? seed.back : null;
  const topic = seed.topic;
  const fromWhy = seed.source === "Change explanation";
  let kind = null;
  let label;
  if (topic) {
    kind = "topic";
    label = text(topic.name, 200) || text(seed.label, 200);
  } else if (fromWhy) {
    kind = "why";
    label = text(seed.title, 200) || UNTITLED_EXPLANATION;
  } else if (back && VIEW_WORDS.test(back.from || "")) {
    kind = "view";
    label = back.from.replace(/^From /, "");
  } else if (seed.origin?.kind === "ask") {
    kind = "ask";
    label = text(seed.origin.label, 200);
  }
  const check =
    seed.check === "resolution" || seed.writtenFrom === "resolution"
      ? "resolution"
      : undefined;
  const split = seedSplit(seed);
  const problem = handedProblem(seed, asked[0]);
  const track = topic ? trackNames(seed, asked) : undefined;
  const href = back?.href || (inApp(seed.origin?.href) && seed.origin.href);
  if (!kind && !check && !split && !problem) return null;
  return {
    kind: kind || "ask",
    ...(label ? { label } : {}),
    ...(href ? { href } : {}),
    ...(check ? { check } : {}),
    ...(split ? { split } : {}),
    ...(problem ? { problem } : {}),
    ...(track ? { track } : {}),
  };
}

/**
 * The answer you want less of that a run's origin names ("Yes" to "Did this
 * trace fail …?"), for the question it was handed over with: the run's first.
 * The questions asked beside it name their own. Null without one.
 */
export const namedProblem = ({ summary }) =>
  summary?.scope?.origin?.problem || null;

/** The summary's `split` parameter for an origin's split, or null. */
export function splitParam(origin) {
  const split = origin?.split;
  if (!split?.by) return null;
  const { by, value, at } = split;
  return JSON.stringify({
    by,
    ...(value ? { value } : {}),
    ...(at ? { at } : {}),
  });
}

/** A run's way back inside the hub, `{label, href}`, or null for Ask's. */
export function originBack(origin) {
  if (!origin || !inApp(origin.href) || !text(origin.label, 200)) return null;
  return { label: text(origin.label, 200), href: origin.href };
}

/**
 * A run's way back inside the hub: where it came from, else, for a run
 * scoped to a topic that kept no origin (a seeded or older run), that
 * topic's page, named for the topic. Null for Ask's own way back.
 * `topicHref(lens, topicId)` builds the topic page's link.
 */
export function runBack(origin, topic, topicHref) {
  const kept = originBack(origin);
  if (kept) return kept;
  const name = text(topic?.name, 200);
  if (!name || !topic?.topic_id || !topic?.lens || !topicHref) return null;
  const href = topicHref(topic.lens, String(topic.topic_id));
  return inApp(href) ? { label: name, href } : null;
}

/** How a split's two sides are named: "Prompt v2.4" against the rest. */
export function splitSides(split, noun) {
  const named = split?.label || split?.value || "";
  if (split?.by === "window")
    return { with: "After the change", without: "Before the change" };
  if (split?.by === "model")
    return { with: `${named} ${noun}`.trim(), without: "Other models" };
  return { with: `${named} ${noun}`.trim(), without: "Earlier versions" };
}

/** "Split by prompt version", "Split by model", "Split by the change". */
export const splitTitle = (split) =>
  split?.by === "model"
    ? "Split by model"
    : split?.by === "window"
      ? "Split by the change"
      : "Split by prompt version";
