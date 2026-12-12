import { unitWord } from "src/sections/projects/observePopulation";
import {
  CUSTOM,
  datePresetOf,
  defaultScope,
  presetWindow,
  scopeFromSeed,
  scopeLabel,
  splitWindow,
  windowItem,
} from "src/sections/projects/observeScope";
import { handedIds } from "./askPopulation";

/**
 * What a new question reads: the rows handed over by id (a selection, fixed),
 * else the hand-over's date and filters, else the past week.
 */
export function seedScope(seed, unit, now = new Date()) {
  if (!seed) return defaultScope(unit, now);
  const scope = scopeFromSeed(seed, unit, now);
  const ids = handedIds(seed);
  if (!ids) return scope;
  return {
    ...scope,
    ids,
    label:
      seed.label ||
      `${ids.length.toLocaleString()} selected ${unitWord(unit, ids.length)}`,
  };
}

// A question asked from a change explanation splits its run's answers in
// two: the rows of the prompt version or model that leads against the
// rest, or, without one, the rows from the onset on against those before.
// The split rides in the run's URL, so a reload keeps it. The server reads
// `by`, `value` and `at`; `label` names the first side on the page (a
// prompt version's value is its id), and `bad`, when the seed names it, is
// the answer that is worse for the question.
export const ASK_SPLIT_PARAM = "split";
const SPLIT_BY_LANE = { prompt: "prompt_version", model: "model" };
const SPLIT_BY = new Set(["prompt_version", "model", "window"]);
const MAX_SPLIT_VALUE = 255;

const isTime = (value) =>
  typeof value === "string" && Number.isFinite(Date.parse(value));

const dayWord = (value) =>
  new Date(Date.parse(value)).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });

const text = (value) =>
  value === null || value === undefined ? "" : String(value).trim();

// `{by, value, label, bad?}` or `{by: "window", at, label, bad?}`, or null
// when the parts don't make a split.
function normalSplit({ by, value, at, label, bad }) {
  if (!SPLIT_BY.has(by)) return null;
  const worse = text(bad);
  const withBad = (split) =>
    worse && worse.length <= MAX_SPLIT_VALUE ? { ...split, bad: worse } : split;
  if (by === "window") {
    return isTime(at)
      ? withBad({ by, at, label: text(label) || dayWord(at) })
      : null;
  }
  const named = text(value);
  if (!named || named.length > MAX_SPLIT_VALUE) return null;
  return withBad({ by, value: named, label: text(label) || named });
}

/**
 * The split a hand-off seed asks for: by the version or model its `split`
 * names, else before and after the start of its `windows.after`; null for
 * a seed with neither (every seed but a change explanation's).
 */
export function seedSplit(seed) {
  const split = seed?.split;
  const by = SPLIT_BY_LANE[split?.lane];
  const bad = split?.bad ?? seed?.bad;
  const named = by
    ? normalSplit({ by, value: split.value, label: split.label, bad })
    : null;
  if (named) return named;
  const at = seed?.windows?.after?.[0];
  return isTime(at) ? normalSplit({ by: "window", at, bad }) : null;
}

/**
 * The split a run asked from the composer keeps: the seed's, with its bad
 * answer only while the one question asked is still the seed's own (an
 * edited question can have another worse answer).
 */
export function askedSplitFor(split, seed, questions) {
  if (!split?.bad) return split;
  const seeded = text(seed?.questions?.[0]?.question);
  const asked = questions?.length === 1 ? text(questions[0]?.question) : "";
  if (seeded && asked === seeded) return split;
  const kept = { ...split };
  delete kept.bad;
  return kept;
}

/** A split as the run's URL keeps it. */
export const splitParam = (split) => JSON.stringify(split);

/** The split a run's URL keeps, or null when there is none to read. */
export function readSplitParam(raw) {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? normalSplit(parsed) : null;
  } catch {
    return null;
  }
}

/** The summary's `split` parameter: only what the server reads. */
export function splitRequest(split) {
  if (!split) return null;
  return JSON.stringify(
    split.by === "window"
      ? { by: split.by, at: split.at }
      : { by: split.by, value: split.value },
  );
}

/** "split by prompt version", "split by model", "split at Nov 24", or "". */
export function splitWords(split) {
  if (!split) return "";
  if (split.by === "window") return `split at ${split.label}`;
  return split.by === "model" ? "split by model" : "split by prompt version";
}

/**
 * The scope a finished run starts again with. A preset's window moves to
 * now, so "Past 7D" means the past seven days from this moment; a custom
 * range, and a run from before presets were kept, read the same window.
 * Rows named by id are read again as they are (users in the same window).
 */
export function rerunScope(scope = {}, fallback = {}, now = new Date()) {
  const label = scope.label || fallback.label;
  if (scope.ids?.length)
    return {
      filters: scope.filters || [],
      window: fallback.window ?? null,
      label,
    };
  const preset = scope.date_preset;
  const fresh = preset && preset !== CUSTOM ? presetWindow(preset, now) : null;
  const { window, filters } = splitWindow(scope.filters);
  if (!fresh)
    return {
      filters: scope.filters || [],
      window: window || fallback.window || null,
      datePreset: datePresetOf(preset),
      label,
    };
  return {
    filters: [...filters, windowItem(fresh)],
    window: fresh,
    datePreset: preset,
    label: scopeLabel({ dateOption: preset, window: fresh, filters }),
  };
}
