import { relatedFilter } from "../api/splitApi";

// Split view: each topic as a row of dots, one per value of the Split by
// property, set against the rest of the same topic. The server decides which
// value is clearly worse or better (8 points on a rate, 12% on any other
// measure, on 30 or more units); this module only reads its answer.

// The fold of many small values. Never "Other": a topic can be called that.
export const OTHER_NAME = "All other values";
// Each value's mark when a split has two to five of them, so values read
// apart without colour, which is kept for worse and better.
export const SHAPES = ["circle", "square", "diamond", "triangle", "down"];
// The suggestions a blocked split offers, as the picker's Suggested.
const MAX_SUGGESTIONS = 3;

/** A value's name: the fold's own name, else the server's label. */
export function valueName(value) {
  if (value?.is_other) return OTHER_NAME;
  return String(value?.label ?? value?.v ?? "");
}

// The reading of the other values in a topic, each weighing as many sessions
// as have one (a vote, an eval's result), as the server compares each value
// with; null when no other value has one.
function restOf(cells, cell) {
  let count = 0;
  let total = 0;
  for (const other of cells) {
    if (other === cell || !Number.isFinite(other.value)) continue;
    count += other.measured;
    total += other.value * other.measured;
  }
  return count ? total / count : null;
}

// How far a value sits from the rest of its topic, negative = worse: points
// on a rate, a share of the rest on any other measure.
function oriented(cell, measure) {
  if (!Number.isFinite(cell.value) || !Number.isFinite(cell.rest)) return null;
  const raw =
    measure?.unit === "pct"
      ? cell.value - cell.rest
      : cell.rest
        ? (cell.value - cell.rest) / Math.abs(cell.rest)
        : 0;
  return measure?.higher_is_better === false ? -raw : raw;
}

/**
 * The split's rows in the server's order (topics with a clear gap first,
 * worst gap first, then the quiet ones by size), joined to the topics the
 * page shows by id. Each cell carries its value's name, whether it is the
 * fold or "Not set", the server's worse and better flags, and the reading of
 * the rest of its topic. `worst` is the clearly worse value of a row with a
 * gap.
 */
export function splitRows(breakdown, topics, measure) {
  const values = valuesOf(breakdown);
  const shown = new Map((topics ?? []).map((t) => [String(t.id), t]));
  return (breakdown?.rows ?? [])
    .filter((row) => shown.has(String(row.topic_id)))
    .map((row) =>
      entryOf(row, shown.get(String(row.topic_id)), values, measure),
    );
}

/**
 * The split's sessions in none of the topics, as one more entry, or null when
 * it has none. It is no topic: it opens nothing and no value of it is called
 * out. On Where AI falls short most of them had no problem, and on How users
 * feel most showed no feeling.
 */
export function restRow(breakdown, lensId, measure) {
  const row = breakdown?.other;
  if (!(row?.sessions > 0)) return null;
  let name = "Other";
  if (lensId === "short") name = "No problem, or in no topic";
  if (lensId === "feel") name = "Showed no feeling, or in no topic";
  const topic = { id: "other", name, is_other: true };
  return entryOf(row, topic, valuesOf(breakdown), measure);
}

const valuesOf = (breakdown) =>
  new Map((breakdown?.values ?? []).map((v) => [v.v, v]));

// One row of the split joined to its topic.
function entryOf(row, topic, values, measure) {
  const cells = (row.cells ?? []).map((cell) => {
    const value = values.get(cell.v) ?? { v: cell.v, label: cell.v };
    return {
      v: cell.v,
      name: valueName(value),
      sessions: Number(cell.sessions) || 0,
      // Those with a value of the measure, which `value` is over.
      measured: Number(cell.measured ?? cell.sessions) || 0,
      value: Number.isFinite(cell.value) ? cell.value : null,
      worse: Boolean(cell.worse),
      better: Boolean(cell.better),
      tooFew: Boolean(cell.too_few),
      other: Boolean(value.is_other),
      unset: Boolean(value.is_unset),
    };
  });
  for (const cell of cells) {
    cell.rest = restOf(cells, cell);
    cell.gap = oriented(cell, measure);
  }
  const worse = cells.filter((cell) => cell.worse);
  const worst = row.quiet
    ? null
    : worse.reduce(
        (low, cell) =>
          low === null || (cell.gap ?? 0) < (low.gap ?? 0) ? cell : low,
        null,
      );
  return {
    topic,
    sessions: Number(row.sessions) || 0,
    value: Number.isFinite(row.value) ? row.value : null,
    gapLabel: row.gap_label || "",
    quiet: Boolean(row.quiet) || !worst,
    cells,
    worst,
  };
}

// 1, 2 or 5 times a power of ten: a step that reads well on an axis.
function niceStep(span, count) {
  const raw = span / Math.max(1, count);
  const power = 10 ** Math.floor(Math.log10(raw || 1));
  const unit = raw / power;
  const step = unit <= 1 ? 1 : unit <= 2 ? 2 : unit <= 5 ? 5 : 10;
  return step * power;
}

/**
 * The shared axis every row's dots sit on. A rate always reads 0–100%, so
 * two splits compare at a glance; any other measure spans the values shown,
 * padded a little, with up to five round ticks.
 */
export function splitScale(rows, unit) {
  if (unit === "pct")
    return { lo: 0, hi: 1, ticks: [0, 0.2, 0.4, 0.6, 0.8, 1] };
  const values = rows
    .flatMap((row) => row.cells.map((cell) => cell.value))
    .filter(Number.isFinite);
  if (!values.length) return { lo: 0, hi: 1, ticks: [] };
  const low = Math.min(...values);
  const high = Math.max(...values);
  const pad = (high - low) * 0.06 || Math.abs(high) * 0.1 || 1;
  const lo = low >= 0 ? Math.max(0, low - pad) : low - pad;
  const hi = high + pad;
  const step = niceStep(hi - lo, 4);
  const ticks = [];
  for (let tick = Math.ceil(lo / step) * step; tick <= hi; tick += step)
    ticks.push(Number(tick.toPrecision(12)));
  return { lo, hi, ticks };
}

/** Where a reading sits on the axis, from 0 to 100 (%). */
export function position(value, scale) {
  const span = scale.hi - scale.lo || 1;
  return Math.min(100, Math.max(0, ((value - scale.lo) / span) * 100));
}

/**
 * The key to the values' marks: with two to five values (the fold left
 * out), each gets its own shape and shade, in the server's order; with more,
 * every value shares one mark. `fold` says whether the fold shows.
 */
export function valueKey(breakdown) {
  const values = breakdown?.values ?? [];
  const named = values.filter((value) => !value.is_other);
  const marked = named.length >= 2 && named.length <= SHAPES.length;
  return {
    marked,
    items: marked
      ? named.map((value, index) => ({
          v: value.v,
          name: valueName(value),
          shape: SHAPES[index],
          index,
          count: named.length,
        }))
      : [],
    fold: values.some((value) => value.is_other),
  };
}

/**
 * The notes under a split's title: how a number attribute was cut, how many
 * values a long list kept, and the server's other notes (a filter on the
 * split key, a capped read), each once.
 */
export function splitNotes(breakdown) {
  const notes = [];
  const property = breakdown?.property ?? {};
  if (property.kind === "buckets")
    notes.push("Number attribute, split at its quartiles.");
  const named = (breakdown?.values ?? []).filter(
    (value) => !value.is_other && !value.is_unset,
  ).length;
  for (const part of String(breakdown?.note ?? "").split(". ")) {
    const text = part.trim().replace(/\.$/, "");
    if (!text) continue;
    if (/^Top \d+ of/.test(text)) {
      const distinct = Number(property.distinct);
      notes.push(
        `Top ${named} of ${Number.isFinite(distinct) && distinct > 0 ? distinct.toLocaleString("en-US") : "many"} values. The rest are grouped as ${OTHER_NAME}.`,
      );
    } else notes.push(`${text}.`);
  }
  return notes;
}

/**
 * The filter-scope line of a filtered split: "12,400 sessions · 2 filters",
 * and its tooltip. Null with no filters.
 */
export function scopeLine(breakdown, filterCount, units, keyFiltered = false) {
  if (!filterCount) return null;
  const sessions = Number(breakdown?.sessions_total) || 0;
  const many = units?.many || "sessions";
  const one = units?.one || "session";
  const key = breakdown?.property?.label || breakdown?.property?.key;
  const narrowed =
    keyFiltered || /Filtered to \d+ values? of/.test(breakdown?.note ?? "");
  // The values the filter kept (Other and Not set are not values).
  const kept = (breakdown?.values ?? []).filter(
    (value) => !value?.is_other && !value?.is_unset,
  ).length;
  const which =
    narrowed && key
      ? kept
        ? ` Filtered to ${kept} ${kept === 1 ? "value" : "values"} of ${key}.`
        : ` Only the values of ${key} the filter keeps are shown.`
      : "";
  return {
    count: sessions.toLocaleString("en-US"),
    text: ` ${sessions === 1 ? one : many} · ${filterCount} ${filterCount === 1 ? "filter" : "filters"}`,
    tip: `Each value is compared with the rest of its topic inside the filter.${which}`,
  };
}

/** The suggested splits a blocked split offers, without the one it is. */
export function blockedSuggestions(blocked, key) {
  return (blocked?.suggestions ?? [])
    .filter((item) => item?.key && item.key !== key)
    .slice(0, MAX_SUGGESTIONS);
}

/**
 * The panel rows a filter on the split key (or one of its aliases, such as
 * Provider for Model) leaves out, so "Remove filter" keeps every other one.
 */
export function rowsWithoutSplitKey(rows, key) {
  return (rows ?? []).filter(
    (row) => !relatedFilter({ column_id: row?.field }, key),
  );
}
