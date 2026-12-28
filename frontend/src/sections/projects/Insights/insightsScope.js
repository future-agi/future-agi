import { unitWord } from "src/sections/projects/observePopulation";
import { DATE_OPTION_LABELS } from "src/sections/projects/LLMTracing/DateRangePill";
import {
  CUSTOM,
  customRangeLabel,
  isPresetOption,
  isoWindow,
  reanchorScope as reanchorPreset,
  scopeApiFilters,
  scopeLabel,
  splitWindow,
} from "src/sections/projects/observeScope";
import { formatCount } from "./insightsFormat";

// What a report reads, and the request bodies that start it.
//
// The page edits the shared Observe scope (see observeScope): {unit, filters,
// dateOption, window, label}. A report stores it as {filters, label, preset,
// window}:
//   filters  the backend filters of a Traces / Sessions / Users list, its
//            created_at window included; the server reads the rows they match
//   preset   an Observe date preset ("7D", "Today", …), re-anchored to now
//            when the report runs again, or "Custom" for a fixed range;
//            "fixed" is a handed-over set of rows (e.g. every session Instant
//            eval answered "No"), which cannot be read again from filters
//   window   [startISO, endISO] — the backend reads each unit within it (for
//            users: only what they did in the window).
// Reports saved before Observe's presets keep working: "7d" and "30d" read as
// "7D" and "30D", and "24h", which no Observe preset matches, stays a rolling
// 24 hours.

export const FIXED_PRESET = "fixed";
export const LEGACY_DAY = "24h";
const LEGACY_PRESETS = { "7d": "7D", "30d": "30D" };
const DAY_MS = 24 * 3600 * 1000;
export const SAMPLE_SIZES = [50, 100, 300, 500, 1000];

/** The sizes to offer: the fixed ones, and the one chosen if it isn't. */
export const sampleSizeOptions = (current) =>
  Number.isInteger(current) && !SAMPLE_SIZES.includes(current)
    ? [...SAMPLE_SIZES, current].sort((a, b) => a - b)
    : SAMPLE_SIZES;
export const DEFAULT_SAMPLE_SIZE = 300;
const MIN_SAMPLE_SIZE = 10;
const LABEL_MAX = 300;

export const isFixedScope = (scope) => scope?.preset === FIXED_PRESET;

/** A saved report's latest scope: the report's own, else its last run's. */
export const lastScope = (config) =>
  config?.scope && Object.keys(config.scope).length
    ? config.scope
    : config?.latest_run?.scope || {};

/** The Observe date option a saved scope reads; null for all time. */
export function savedDateOption(saved = {}) {
  const { preset } = saved;
  if (preset === LEGACY_DAY) return LEGACY_DAY;
  if (LEGACY_PRESETS[preset]) return LEGACY_PRESETS[preset];
  if (preset === CUSTOM || isPresetOption(preset)) return preset;
  return splitWindow(saved.filters).window || saved.window ? CUSTOM : null;
}

const legacyDayWindow = (now) => [
  new Date(now.getTime() - DAY_MS).toISOString(),
  now.toISOString(),
];

/**
 * A scope for its next run: a preset's window moves to now (a legacy "24h"
 * to the 24 hours ending now); a custom range, all time and a fixed set stay.
 */
export function reanchorScope(scope, now = new Date()) {
  if (scope?.dateOption === LEGACY_DAY)
    return { ...scope, window: legacyDayWindow(now) };
  return reanchorPreset(scope, now);
}

/** A saved scope as the scope bar edits it, its window moved to now. */
export function editableScope(saved = {}, unit, now = new Date()) {
  const { window, filters } = splitWindow(saved.filters);
  const dateOption = savedDateOption(saved);
  const scope = reanchorScope(
    {
      unit,
      filters,
      dateOption: dateOption || undefined,
      window: isoWindow(window || saved.window),
      ...(unit === "users" && saved.search?.trim()
        ? { search: saved.search.trim() }
        : {}),
    },
    now,
  );
  return { ...scope, label: scopeLabel(scope) };
}

// The periods the Topics tab offers that a report can have read, in days.
const TOPICS_DAYS = { "7D": 7, "30D": 30, "3M": 90 };

/**
 * The Topics period that shows the days a run read, in days: its preset is
 * one Topics offers, it read them unfiltered, and no more than a seventh of
 * them has passed since. Null when Topics would show another period.
 */
export function sameTopicsDays(run, now = Date.now()) {
  const scope = run?.scope || {};
  const days = TOPICS_DAYS[savedDateOption(scope)];
  const ran = Date.parse(run?.started_at || run?.created_at || "");
  if (!days || !(now - ran <= (days / 7) * DAY_MS)) return null;
  const narrowed =
    scope.search?.trim() || splitWindow(scope.filters).filters.length > 0;
  return narrowed ? null : days;
}

/** What the date pill says for a date the Observe presets don't name. */
export const scopeDateLabel = (scope) =>
  scope?.dateOption === LEGACY_DAY
    ? "Past 24h"
    : !scope?.window
      ? "All time"
      : undefined;

// "Dec 13–19 · 1 filter" for a stored scope with no label; "" when it holds
// no date and no filter (all of the data, which the caller names).
function unlabelledScope(scope) {
  if (!scope || typeof scope !== "object") return "";
  const split = splitWindow(scope.filters);
  const window = isoWindow(split.window || scope.window);
  const filters = split.filters;
  const dateOption = savedDateOption({ ...scope, window });
  if (!window && !dateOption && !filters.length) return "";
  const label = scopeLabel({
    dateOption: dateOption || undefined,
    window,
    filters,
  });
  const custom = DATE_OPTION_LABELS[CUSTOM];
  const days =
    dateOption === CUSTOM && label.startsWith(custom)
      ? customRangeLabel(window)
      : undefined;
  return days ? days + label.slice(custom.length) : label;
}

/**
 * A stored scope's label as a report shows it: a custom range names the days
 * it read ("Oct 22–23 · 1 filter"), as the scope bar does; any other scope
 * reads as stored. A scope saved with no label (written by the server, not
 * the scope bar) is described from its date and filters, so it never reads
 * as all data when it covers one week.
 */
export function shownScopeLabel(scope) {
  if (!scope?.label && !isFixedScope(scope)) return unlabelledScope(scope);
  const label = scope?.label || "";
  const custom = DATE_OPTION_LABELS[CUSTOM];
  const days =
    scope?.preset === CUSTOM && label.startsWith(custom)
      ? customRangeLabel(scope.window)
      : undefined;
  return days ? days + label.slice(custom.length) : label;
}

/** The scope a report stores and a run is started with. */
export function storedScope(scope) {
  const stored = {
    filters: scopeApiFilters(scope),
    label: (scope.label || scopeLabel(scope)).slice(0, LABEL_MAX),
  };
  if (scope.dateOption) stored.preset = scope.dateOption;
  if (scope.window) stored.window = scope.window;
  if (scope.search) stored.search = scope.search;
  return stored;
}

/** What the server counts for a scope: its filters (window in) and search. */
export const countedScope = (scope) => ({
  filters: scopeApiFilters(scope),
  ...(scope?.search ? { search: scope.search } : {}),
});

/**
 * A report's scope as a hand-over to the Ask page, so a question measures the
 * rows the report read: its filters, search and date, a preset's window moved
 * to now. A legacy "24h" goes as a custom range (Instant eval keeps Observe
 * presets only). Null for rows handed over, and for all time, which the Ask
 * page has no window for.
 */
export function askSeed(saved = {}, unit, now = new Date()) {
  if (isFixedScope(saved)) return null;
  const scope = editableScope(saved, unit, now);
  if (!scope.window) return null;
  const dateOption =
    scope.dateOption === LEGACY_DAY ? CUSTOM : scope.dateOption || CUSTOM;
  return {
    unit,
    filters: scopeApiFilters(scope),
    dateOption,
    window: scope.window,
    ...(scope.search ? { search: scope.search } : {}),
    label: scopeLabel({ ...scope, dateOption }),
  };
}

/**
 * A handed-over set of rows. `window`, when the rows come from a report that
 * read them in one, goes with them: the run reads each row within it (for
 * users: only what they did in it), as the source report did.
 */
export function fixedScope(label, window) {
  const scope = {
    label: String(label || "").slice(0, LABEL_MAX),
    preset: FIXED_PRESET,
  };
  const bounds = isoWindow(window);
  if (bounds) scope.window = bounds;
  return scope;
}

const OP_LABEL = {
  equals: "is",
  not_equals: "is not",
  in: "is one of",
  not_in: "is not one of",
  contains: "contains",
  not_contains: "does not contain",
  greater_than: ">",
  greater_than_or_equal: "≥",
  less_than: "<",
  less_than_or_equal: "≤",
  between: "between",
  not_between: "not between",
  is_null: "is empty",
  is_not_null: "is set",
};

const humanColumn = (id) =>
  String(id || "filter")
    .replace(/[_.]+/g, " ")
    .replace(/^\w/, (c) => c.toUpperCase());

/** "Status is ERROR", "Did the agent … · No" for an answer filter. */
export function describeFilter(item) {
  const config = item?.filter_config || {};
  if (config.col_type === "EVAL_METRIC")
    return `${[].concat(config.filter_value ?? []).join(" or ")} · ${item.display_name || "answer"}`;
  const value = Array.isArray(config.filter_value)
    ? config.filter_value.join(", ")
    : `${config.filter_value ?? ""}`;
  const field = item?.display_name || humanColumn(item?.column_id);
  return `${field} ${OP_LABEL[config.filter_op] || config.filter_op || ""} ${value}`
    .replace(/\s+/g, " ")
    .trim();
}

/** Rows from a list or a hand-off, cleaned to what the run endpoint accepts. */
export function toPopulation(items = []) {
  const seen = new Set();
  const out = [];
  items.forEach((item) => {
    const id = item?.id == null ? "" : String(item.id).trim();
    if (!id || id.length > 255 || seen.has(id)) return;
    seen.add(id);
    const row = { id };
    if (item.time) row.time = String(item.time).slice(0, 64);
    if (item.user_id) row.user_id = String(item.user_id).slice(0, 255);
    out.push(row);
  });
  return out;
}

const clampSample = (size) =>
  Math.min(
    1000,
    Math.max(MIN_SAMPLE_SIZE, Math.round(size || DEFAULT_SAMPLE_SIZE)),
  );

export const cleanAttributes = (attributes = []) =>
  attributes
    .filter((a) => a?.key?.trim())
    .map((a) => ({
      key: a.key.trim(),
      type: a.type || "boolean",
      description: (a.description || "").trim().slice(0, 300),
      filter_by: a.type === "boolean" ? Boolean(a.filter_by) : false,
    }));

/** The config part shared by draft-preview and new-run requests. */
export function buildConfig(draft) {
  const config = {
    name: (draft.name || "").trim().slice(0, 255),
    unit: draft.unit,
    lens: draft.lens,
    question: (draft.question || "").trim().slice(0, 500),
    agent_description: (draft.agentDescription || "").trim().slice(0, 500),
    instructions: (draft.instructions || "").trim().slice(0, 1000),
    attributes: cleanAttributes(draft.attributes),
  };
  if (draft.sampleSize) config.sample_size = clampSample(draft.sampleSize);
  return config;
}

// Rows handed over ride along; a scope of filters is read on the server.
const withPopulation = (body, population) =>
  population?.length ? { ...body, population: toPopulation(population) } : body;

/** POST insightsRuns for a new report. */
export function buildRunPayload({ projectId, draft, scope, population }) {
  const sampleSize = clampSample(draft.sampleSize);
  return withPopulation(
    {
      project_id: projectId,
      config: { ...buildConfig(draft), sample_size: sampleSize },
      scope,
      sample_size: sampleSize,
    },
    population,
  );
}

/** POST insightsRuns for another run of a saved report. */
export function buildRerunPayload({
  projectId,
  configId,
  scope,
  population,
  sampleSize,
  resetTaxonomy = false,
}) {
  const body = {
    project_id: projectId,
    config_id: configId,
    scope,
  };
  if (sampleSize) body.sample_size = clampSample(sampleSize);
  // "Rediscover categories" goes with the run: the server forgets the saved
  // categories only once the run is allowed to start.
  if (resetTaxonomy) body.reset_taxonomy = true;
  return withPopulation(body, population);
}

/**
 * "Analysing all 108 sessions" / "Analysing a random sample of 300 of 12,345
 * sessions". The server draws a scope's sample uniformly at random; rows
 * handed over (`handedOver`) are sampled evenly across them.
 */
export function sampleSentence({
  unit,
  total,
  isLowerBound,
  sampleSize,
  handedOver = false,
  ofTotal,
}) {
  if (!Number.isFinite(total) || total <= 0) return "";
  const word = unitWord(unit, total);
  const totalText = `${formatCount(total)}${isLowerBound ? "+" : ""}`;
  // Rows handed over as a sample of a larger selection (a map selection's
  // 142 of 12,551) are every row read, never all of the selection.
  if (total <= sampleSize && !isLowerBound && Number(ofTotal) > total)
    return `Analysing ${totalText} of ${formatCount(ofTotal)} ${unitWord(unit, ofTotal)}`;
  if (total <= sampleSize && !isLowerBound)
    return `Analysing all ${totalText} ${word}`;
  const size = Math.min(sampleSize, total);
  const kind = handedOver ? "an even sample" : "a random sample";
  return `Analysing ${kind} of ${formatCount(size)} of ${totalText} ${word}`;
}

/**
 * The sample picker's tooltip: "Reads 2% of them, picked at random", or
 * "Reads every one". Rows handed over are sampled evenly across them. Empty
 * while the total isn't known, or is still being counted past the sample.
 */
export function sampleShareTip({
  total,
  isLowerBound,
  sampleSize,
  handedOver = false,
  ofTotal,
}) {
  if (!Number.isFinite(total) || total <= 0) return "";
  if (total <= sampleSize && !isLowerBound && Number(ofTotal) > total)
    return "Reads every one handed over, a sample of the selection";
  if (total <= sampleSize) return isLowerBound ? "" : "Reads every one";
  const share = (sampleSize * 100) / total;
  // A sample short of everything never reads as 100%. Against a total still
  // climbing the share is a bound, so it rounds up.
  const bound = Math.ceil(share);
  const percent =
    share < 1
      ? "under 1%"
      : isLowerBound
        ? bound >= 100
          ? "under 100%"
          : `at most ${bound}%`
        : `${Math.min(99, Math.round(share))}%`;
  const how = handedOver ? "spread evenly" : "picked at random";
  return `Reads ${percent} of them, ${how}`;
}

/** The topic a seed's rows came from: "Topics: Refunds" gives "Refunds". */
export function seedTopic(seed) {
  const match = /^Topics:\s*(.+)$/.exec(seed?.source || "");
  return match ? match[1].trim() : "";
}

/**
 * What a hand-off's label says beyond its source: "Refund status" for the
 * label "Refund status · Support report" from "Support report". A part of
 * the label the source already names is left out, so an Ask hand-off's
 * "No · <question>" from "Instant eval: <question>" reads "No". Empty when
 * the label only names the source again.
 */
export function scopeRest(scopeText, source) {
  const rest =
    source && scopeText?.endsWith(` · ${source}`)
      ? scopeText.slice(0, -` · ${source}`.length)
      : scopeText;
  const named = (part) =>
    part === source || Boolean(source?.endsWith(`: ${part}`));
  if (!rest || named(rest)) return "";
  return rest
    .split(" · ")
    .filter((part) => part && !named(part))
    .join(" · ");
}

/**
 * The scope in one line, its count first: "184,230 sessions" and
 * " · Past 7D · 1 filter"; rows from a topic read " in topic Refunds", other
 * rows handed over " from <source> · <label>", naming the source once.
 */
export function scopeHeadline({
  unit,
  total,
  isLowerBound,
  scopeText,
  topic,
  source,
}) {
  if (!Number.isFinite(total)) return null;
  const count = `${formatCount(total)}${isLowerBound ? "+" : ""} ${unitWord(unit, total)}`;
  const rest = scopeRest(scopeText, source);
  const label = rest ? ` · ${rest}` : "";
  // What a topic's label adds ("newest of 12,480") follows its name, so a
  // report on part of a topic says so.
  const detail = topic
    ? ` in topic ${topic}${label}`
    : source
      ? ` from ${source}${label}`
      : label;
  return { count, detail };
}

export const effectiveSample = (total, sampleSize) =>
  Number.isFinite(total) ? Math.min(total, sampleSize) : sampleSize;

// How Topics reads a unit to sort it, by its reading model: Fast is a small
// model, the others read with a larger one but only enough to sort it, and
// Basic reads with no model at all.
const TOPICS_READ = {
  basic: "without a model",
  fast: "with a small model",
};
const TOPICS_SHORT_READ = "with a short read";

/**
 * Why a report on a topic's units costs more than Topics did to sort them,
 * as the design says it under a topic's New report. The credits come from
 * the project's prices (E38: per 1,000 units) where it is billed; Topics'
 * at the model it reads with (none in Basic mode).
 */
export function topicCostNote({
  one = "session",
  pricing,
  model,
  basic = false,
}) {
  const perK = pricing?.billed ? pricing.per_1k || {} : {};
  const reading = model || "fast";
  const each = Number.isFinite(perK.reports) ? perK.reports / 1000 : null;
  const sort = basic ? null : perK.topics?.[reading];
  const credits = (n) =>
    `about ${Number(n.toFixed(n < 10 ? 1 : 0)).toLocaleString("en-US")} ${n === 1 ? "credit" : "credits"}`;
  const report = each === null ? "" : `, ${credits(each)} each`;
  const topics = Number.isFinite(sort) ? `, ${credits(sort)} per 1,000` : "";
  const how = basic
    ? TOPICS_READ.basic
    : TOPICS_READ[reading] || TOPICS_SHORT_READ;
  return `Why it costs more than Topics: a report reads each ${one} in depth with a larger model${report}. Topics sorts every ${one} ${how}${topics}.`;
}

/**
 * Evenly spaced picks, so a preview sees the window's spread rather than one
 * busy hour; each `offset` shifts to a different, still spread, set.
 */
export function spreadPick(items = [], count = 3, offset = 0) {
  if (items.length <= count) return items.slice();
  const step = items.length / count;
  const shift = offset * Math.max(1, Math.floor(step / 2));
  return Array.from(
    { length: count },
    (_, i) => items[(Math.floor(i * step) + shift) % items.length],
  );
}
