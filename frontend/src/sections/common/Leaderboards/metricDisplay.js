// How a leaderboard shows a metric: a name, a number format and a direction,
// all read from what the metric DECLARES (the R1 `metric_defs` entry the board
// carries as a column). Nothing here guesses from a value's range or from the
// spelling of a key.
//
// Fields a column carries on this tree (eval defs, results_catalog.py):
//   key, name, label, kind ("eval"), output_type ("pass_fail" | "score" |
//   "choice" | null), higher_is_better (true | false | null), direction,
//   pass_threshold, choice_scores, template_id, latest_version, versions.
// System columns (leaderboard_fields.SYSTEM): key ops:cost / ops:latency /
// ops:tokens, name, unit ("USD" | "ms" | "tokens"), kind "system", label,
// higher_is_better false.
import {
  EMPTY,
  MINUS,
  fmtCost,
  fmtLatency,
  fmtNumber,
  fmtPct,
  fmtScore,
  fmtTokens,
} from "src/sections/common/format/fmt";

const isNum = (v) => typeof v === "number" && Number.isFinite(v);

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/** True for a bare id (a UUID, optionally behind a prefix such as `eval:`). */
export const isBareId = (text) =>
  UUID.test(String(text ?? "").replace(/^[a-z]+:/i, ""));

/** The title shown for a metric that has no usable name. */
export const UNKNOWN_EVALUATOR = "Unknown evaluator";

/** `answer_correctness` -> "Answer correctness"; `ops:latency` -> "Latency". */
export function humanizeKey(key) {
  const raw = String(key ?? "")
    .replace(/^[a-z]+:/i, "")
    // A unit suffix is shown by the value format, not by the name.
    .replace(/[_\-.](ms|usd|tokens)$/i, "");
  const words = raw
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/[_\-.]+/g, " ")
    .trim()
    .replace(/\s+/g, " ");
  if (!words) return "";
  return words.charAt(0).toUpperCase() + words.slice(1).toLowerCase();
}

// A name written as an identifier (no spaces, joined by _ - or .).
const isIdentifier = (text) => /^[A-Za-z0-9]+([_\-.][A-Za-z0-9]+)+$/.test(text);
const readable = (text) => {
  if (isIdentifier(text)) return humanizeKey(text);
  // A single lowercase word (helpfulness) starts with a capital.
  return /^[a-z][a-z0-9]*$/.test(text)
    ? text.charAt(0).toUpperCase() + text.slice(1)
    : text;
};

/**
 * A metric's own name, in words. An id-shaped name (`answer_correctness`,
 * `latency_ms`, `avgTokens`) reads as words, without a trailing unit; a name
 * someone wrote (`Answer correctness`, `output-check`) is kept as it is.
 */
export function humanMetricName(name) {
  const text = typeof name === "string" ? name.trim() : "";
  if (/^[a-z]{2,}$/.test(text))
    return text.charAt(0).toUpperCase() + text.slice(1);
  if (
    !text ||
    !/^[A-Za-z0-9]+(_[A-Za-z0-9]+)+$|^[a-z]+([A-Z][a-z0-9]*)+$/.test(text)
  )
    return text;
  return humanizeKey(text.replace(/_(ms|usd|tokens)$/i, ""));
}

/**
 * The name a column shows: the metric's own `name` (an identifier such as
 * `answer_correctness` reads as words), else a stored label that is not just
 * the raw key, else the humanized key. A bare id never shows: it reads
 * "Unknown evaluator" (callers put the id in a tooltip). A leaderboard's eval
 * that shares its name says where it ran (`ran_in`): "Tone (Prompt versions)".
 */
export function metricTitle(def) {
  const title = ownTitle(def);
  return title && def.ran_in ? `${title} (${def.ran_in})` : title;
}

function ownTitle(def) {
  if (!def) return "";
  const name = typeof def.name === "string" ? def.name.trim() : "";
  if (name && !isBareId(name)) return readable(humanMetricName(name));
  const label = typeof def.label === "string" ? def.label.trim() : "";
  if (label && label !== def.key && !isBareId(label)) return readable(label);
  if (isBareId(def.key)) return UNKNOWN_EVALUATOR;
  return humanizeKey(def.key);
}

const SUFFIX_UNITS = { ms: "ms", s: "s", usd: "usd", tokens: "tokens" };
const UNIT_TEXT = { ms: "ms", s: "s", usd: "USD", tokens: "tokens" };
const KEY_LIKE = /^[a-z0-9]+(?:[_\-.][a-z0-9]+)*$/;

/** A trailing `_ms` / `_s` / `_usd` / `_tokens` of a key-like name, or null. */
const suffixUnit = (name) => {
  const m = /^(.*)[_\-.](ms|s|usd|tokens)$/.exec(name);
  return m && KEY_LIKE.test(name) ? SUFFIX_UNITS[m[2]] : null;
};

/** The unit a metric carries: declared (`unit`), else the name's suffix. */
export function metricUnitOf(def) {
  const declared = declaredUnit(def);
  if (declared) return declared;
  const name = typeof def?.name === "string" ? def.name.trim() : "";
  return name ? suffixUnit(name) : null;
}

/**
 * What a metric is called on screen: words, with a money or token unit in
 * brackets (`cost_usd` -> "Cost (USD)", `latency_ms` -> "Latency",
 * `answer_correctness` -> "Answer correctness"). A name written in words is
 * kept as written.
 */
export function metricLabel(def, { unit: withUnit = true } = {}) {
  if (!def) return "";
  const title = metricTitle(def);
  if (!title) return "";
  const unit = metricUnitOf(def);
  const keyLike = KEY_LIKE.test(title);
  let base = keyLike ? humanizeKey(title) : title;
  if (unit && keyLike && suffixUnit(title))
    base = humanizeKey(title.replace(/[_\-.](ms|s|usd|tokens)$/, ""));
  // humanizeKey drops `_ms` / `_usd` / `_tokens` but keeps a `_s`, so
  // `response_time_s` reads "Response time s"; drop that leftover word.
  const name = typeof def.name === "string" ? def.name.trim() : "";
  if (suffixUnit(name) === "s") base = base.replace(/\s+s$/i, "");
  // A time metric shows its unit in every value (`0.7 s`), so the label is the name.
  const timeUnit = unit === "ms" || unit === "s";
  const bracket = unit && withUnit && !timeUnit ? ` (${UNIT_TEXT[unit]})` : "";
  if (bracket && base.endsWith(bracket)) return base;
  return `${base}${bracket}`;
}

// The leaderboard's one time rule: seconds with one decimal (`0.7 s`).
export const secsOne = (ms) => `${(ms / 1000).toFixed(1)} s`;

/**
 * A metric's value in one format: milliseconds like Time (p50), USD as
 * money, a rate or a percentage as a percentage, else a plain number.
 */
export function metricValueText(def, v) {
  if (!isNum(v)) return EMPTY;
  if (isRateMetric(def) || def?.output_type === "percentage") return fmtPct(v);
  switch (metricUnitOf(def)) {
    case "ms":
      return secsOne(v);
    case "s":
      return secsOne(v * 1000);
    case "usd":
      return fmtCost(v);
    case "tokens":
      return fmtTokens(v);
    default:
      return def?.output_type === "score" ? fmtScore(v) : fmtNumber(v);
  }
}

/** True when the metric declares a rate (a share of passes). */
export const isRateMetric = (def) => def?.output_type === "pass_fail";

/** The unit a metric declares, normalised: "ms" | "usd" | "tokens" | null. */
export function declaredUnit(def) {
  const u = String(def?.unit ?? "").toLowerCase();
  if (["ms", "usd", "tokens"].includes(u)) return u;
  // An eval has no unit field; the unit its author put in the name is the
  // declaration: `latency_ms`, "Latency (ms)".
  const named = [def?.name, def?.key]
    .map((t) => String(t ?? "").replace(/^[a-z]+:/i, ""))
    .map((t) => /(?:^|[\s_\-.(])(ms|usd|tokens)\)?$/i.exec(t.trim())?.[1])
    .find(Boolean);
  return named ? named.toLowerCase() : null;
}

/** The unit a column's numbers are in, for its header: "%", "ms / s", ... */
export function unitCaption(def) {
  if (isRateMetric(def)) return "%";
  switch (declaredUnit(def)) {
    case "ms":
      return "ms / s";
    case "usd":
      return "USD";
    case "tokens":
      return "tokens";
    default:
      return def?.output_type === "score" ? "score" : "";
  }
}

/** "Higher is better" / "Lower is better", or "" when no direction is declared. */
export function directionWords(def) {
  const d = directionOf(def);
  return d === "up"
    ? "Higher is better"
    : d === "down"
      ? "Lower is better"
      : "";
}

/**
 * The line under a column title: the direction in plain words. The unit is
 * shown beside the values themselves (95.0%, 776 ms), not as jargon here.
 */
export function columnCaption(def) {
  return directionWords(def);
}

/**
 * A value as the metric declares it: a rate as a percentage with one decimal;
 * a declared unit in that unit (time as ms, or seconds from 1 s); any other number plainly (two decimals for a
 * score, grouped digits for a count). Missing -> "—".
 */
export function formatMetricValue(def, v) {
  if (!isNum(v)) return EMPTY;
  if (isRateMetric(def)) return fmtPct(v);
  switch (declaredUnit(def)) {
    case "ms":
      return fmtLatency(v);
    case "usd":
      return fmtCost(v);
    case "tokens":
      return fmtTokens(v);
    default:
      return def?.output_type === "score" ? fmtScore(v) : fmtNumber(v);
  }
}

/**
 * A formatter that writes every value of one column in one unit. A time
 * column whose values all stay under a second reads in ms (`940 ms`); once
 * any value reaches a second, every value reads in seconds (`0.94 s`,
 * `1.19 s`), so one column never mixes ms and s. Other metrics format as
 * formatMetricValue does.
 * @param {object} def
 * @param {number[]} columnValues every value the column shows
 */
export function columnValueFormatter(def, columnValues = []) {
  const plain = (v) => formatMetricValue(def, v);
  if (isRateMetric(def) || declaredUnit(def) !== "ms") return plain;
  const vals = (columnValues ?? []).filter(isNum).map(Math.abs);
  const max = vals.length ? Math.max(...vals) : 0;
  if (Math.round(max) < 1000) return plain;
  const digits = max < 60000 ? 2 : 1;
  return (v) =>
    isNum(v)
      ? `${v < 0 ? MINUS : ""}${(Math.abs(v) / 1000).toFixed(digits)} s`
      : EMPTY;
}

/** "better" direction of a metric: "up" | "down" | null (undeclared). */
export function directionOf(def) {
  if (def?.higher_is_better === true) return "up";
  if (def?.higher_is_better === false) return "down";
  return null;
}

/** "↑ better" / "↓ better", or "" when the metric declares no direction. */
export function directionHint(def) {
  const d = directionOf(def);
  return d === "up" ? "↑ better" : d === "down" ? "↓ better" : "";
}

/** The sort direction that puts the best first (undeclared: high first). */
export const bestDir = (def) =>
  def?.higher_is_better === false ? "asc" : "desc";

/**
 * How full a score's bar is, 0–1, or null when the metric has no natural
 * scale to draw against. A rate fills its own value; any other metric fills
 * relative to the best value in its column (best = full), flipped when lower
 * is better.
 * @param {object} def
 * @param {number} v the value
 * @param {number[]} columnValues every ranked value in the column
 */
export function barFraction(def, v, columnValues = []) {
  if (!isNum(v)) return null;
  if (isRateMetric(def)) return Math.max(0, Math.min(1, v));
  const vals = columnValues.filter(isNum);
  if (!vals.length) return null;
  const max = Math.max(...vals);
  const min = Math.min(...vals);
  if (def?.higher_is_better === false) {
    if (min <= 0 || v <= 0) return null;
    return Math.max(0, Math.min(1, min / v));
  }
  if (def?.higher_is_better === true) {
    if (max <= 0 || v < 0) return null;
    return Math.max(0, Math.min(1, v / max));
  }
  return null;
}

/**
 * A bar on the metric's own domain, for a view that draws one run beside the
 * scale it sits on: {fraction, startLabel, endLabel}, or null when there is
 * nothing to draw against.
 *  - a rate fills 0-100%;
 *  - a score fills the range the eval declares (`min` / `max`), else 0-1
 *    when it has no unit and its values sit in 0-1; a lower-is-better score
 *    fills from its worst end, so the best value is the fullest bar;
 *  - any other metric with a declared direction (a score in ms, USD or
 *    tokens too) fills between the worst and the best run on this board, the
 *    better end full (so a shorter latency is the longer bar).
 */
export function barScale(def, v, columnValues = []) {
  if (!isNum(v)) return null;
  const clamp = (x) => Math.max(0, Math.min(1, x));
  if (isRateMetric(def))
    return { fraction: clamp(v), startLabel: "0%", endLabel: "100%" };
  const dir = directionOf(def);
  const vals = columnValues.filter(isNum);
  const lo = isNum(def?.min) ? def.min : 0;
  const hi = isNum(def?.max) && def.max > lo ? def.max : 1;
  // A score in ms, USD or tokens, or with values outside 0-1, has no 0-1
  // axis to sit on, so it reads against the board's runs below.
  const onOwnRange =
    hi > lo &&
    (hi === def?.max ||
      (!declaredUnit(def) && [v, ...vals].every((x) => x >= 0 && x <= 1)));
  if (def?.output_type === "score" && onOwnRange) {
    if (dir === "down")
      return {
        fraction: clamp((hi - v) / (hi - lo)),
        startLabel: `Worst ${formatMetricValue(def, hi)}`,
        endLabel: `Best ${formatMetricValue(def, lo)}`,
      };
    return {
      fraction: clamp((v - lo) / (hi - lo)),
      startLabel: formatMetricValue(def, lo),
      endLabel: formatMetricValue(def, hi),
    };
  }
  if (!dir || vals.length < 2) return null;
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  if (max === min) return null;
  const best = dir === "up" ? max : min;
  const worst = dir === "up" ? min : max;
  const format = columnValueFormatter(def, vals);
  return {
    fraction: clamp((v - worst) / (best - worst)),
    startLabel: `Worst ${format(worst)}`,
    endLabel: `Best ${format(best)}`,
  };
}

/** The best value of a column by its declared direction (undeclared: max). */
export function bestValue(def, columnValues = []) {
  const vals = columnValues.filter(isNum);
  if (!vals.length) return null;
  return def?.higher_is_better === false
    ? Math.min(...vals)
    : Math.max(...vals);
}

/** "gpt-4o · concise-v2" -> {model: "gpt-4o", prompt: "concise-v2"}. */
export function splitRunName(name) {
  const text = String(name ?? "").trim();
  const i = text.indexOf(" · ");
  if (i < 0) return { model: text, prompt: "" };
  return { model: text.slice(0, i).trim(), prompt: text.slice(i + 3).trim() };
}
