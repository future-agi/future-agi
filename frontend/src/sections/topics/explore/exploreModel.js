import { FLOOR_SESSIONS } from "./api/splitApi";
import {
  formatCost,
  formatCount,
  formatLatency,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { compareOverview, factsFromStats } from "./compare";
import {
  UNTESTED_CHANGE,
  isTested,
  measureFor,
  measureHeader,
  measuresFor,
} from "./measures";
import { topicsFromUnits, unitFacts } from "./topicsFromUnits";

export const VIEWS = [
  { id: "bars", label: "Outcome bars" },
  { id: "time", label: "Over time" },
  { id: "matrix", label: "Heatmap" },
  {
    id: "map",
    label: "Map",
    detail: "Every session as a dot; similar ones sit together",
  },
  { id: "table", label: "Table" },
];

// Two significant figures with the zeros kept, so every score and amount in
// a list reads alike: "3.6", "3.8", "4.0"; "$0.0062", "$0.061".
const TWO_FIGURES = new Intl.NumberFormat("en-US", {
  minimumSignificantDigits: 2,
  maximumSignificantDigits: 2,
});
export const twoFigures = (value) =>
  Number.isFinite(value) ? TWO_FIGURES.format(value) : "–";

// A score: two significant figures under 100 ("3.6", "46"). A numeric span
// attribute shares the unit and can run into the thousands (a token count),
// so from 100 up it prints whole, keeping every digit: "100", "1,234".
const scoreText = (value) =>
  Number.isFinite(value) && Math.abs(value) >= 100
    ? Math.round(value).toLocaleString("en-US")
    : twoFigures(value);

export function metric(value, unit) {
  if (!Number.isFinite(value)) return "–";
  if (unit === "pct") return formatPercent(value);
  if (unit === "ms") return formatLatency(value);
  if (unit === "usd") return formatCost(value);
  if (unit === "count") return formatCount(value);
  if (unit === "score") return scoreText(value);
  return Number(value.toFixed(2)).toLocaleString("en-US");
}

// A change, in one precision per unit wherever it shows: whole points for a
// rate ("↓ 31 pp", "↑ <1 pp" under half a point), two significant figures
// for money and for a score under 100 ("↑ $0.0062", "↓ 0.21"), a score from
// 100 up in whole numbers ("↑ 1,234"), and the unit's own format otherwise.
export function deltaText(value, unit) {
  const magnitude = Math.abs(value);
  let formatted;
  if (unit === "pct") formatted = `${Math.round(magnitude * 100) || "<1"} pp`;
  else if (unit === "usd") formatted = `$${twoFigures(magnitude)}`;
  else if (unit === "score") formatted = scoreText(magnitude);
  else formatted = metric(magnitude, unit);
  return `${value < 0 ? "↓" : "↑"} ${formatted}`;
}

/**
 * A change's text with a sign for its arrow ("+2 pp", "−$0.0062"): how one
 * the server can't tell from the usual ups and downs is written. Arrows and
 * colours are kept for the ones it can.
 */
export const signedChange = (text) =>
  text.replace(/^↓ /, "−").replace(/^↑ /, "+");
/** Why such a change carries no arrow, for its tooltip. */
export const UNPROVEN_CHANGE = "Within the usual ups and downs";
/** Of one that its test told from chance: too small to call out, or, of a
 * large one, read from too few. */
export const SMALL_CHANGE = "A small change";
export const FEW_TO_JUDGE = "Too few to judge";
/** Of a large one whose test's answer is not at hand: chance or too few. */
export const UNCLEAR_CHANGE = "Not clearly a change";
// The server calls a rate's change one under this `q` (stats.SIGNIFICANCE),
// where it is also as many points as it asks for: 5 of a topic's measure.
const PASSES = 0.1;
const CALLED_FROM = 0.05;

/**
 * What the tooltip of a grey change says: that nothing tested it, that it is
 * small, that it is within the usual ups and downs, or that there are too few
 * to judge. Undefined for one that is none of them. `least` is the change from
 * which the server calls one; under it, one with no `q` to say reads as small,
 * which it is either way, and from it on as no clear change.
 */
export function greyTip(reading, unit, least = CALLED_FROM) {
  if (!isTested(reading, unit)) return UNTESTED_CHANGE;
  const small = Math.abs(reading.delta) < least - 1e-9;
  if (small && !(reading.q >= PASSES)) return SMALL_CHANGE;
  if (reading.significant !== false) return undefined;
  if (reading.q === undefined) return UNCLEAR_CHANGE;
  return reading.q < PASSES ? FEW_TO_JUDGE : UNPROVEN_CHANGE;
}

const COMPACT_USD = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumSignificantDigits: 3,
});
// "$1.92k", "$884", "$3.27": an amount short enough for a column or a total.
// Under a dollar it keeps formatCost's cents ("$0.0062").
export function compactUsd(usd) {
  if (!Number.isFinite(usd)) return "–";
  if (Math.abs(usd) < 1) return formatCost(usd);
  return `$${COMPACT_USD.format(usd).replace(/K$/, "k")}`;
}

const MINUS = "−";
const signed = (value, text) => `${value < 0 ? MINUS : "+"}${text}`;

// The unit a "What moved" step is printed in (the server's step_unit): points
// for a rate, else the measure's own unit, or units hit for a count.
const anchorScale = (unit) => (unit === "points" ? 100 : 1);

/** Whether a step in this unit can be better or worse: nothing tests one of
 * money, time or a score, so each of those is grey. */
export const stepsTakeSides = (unit) => unit === "points" || unit === "count";

/** One step of "What moved": "−2.1" points, "+$0.0031", "−120 ms", "+48". */
export function stepText(value, unit) {
  if (!Number.isFinite(value)) return "–";
  const size = Math.abs(value);
  if (unit === "points") return signed(value, size.toFixed(1));
  if (unit === "usd") return signed(value, formatCost(size));
  if (unit === "ms") return signed(value, formatLatency(size));
  if (unit === "count") return signed(value, formatCount(size));
  return signed(value, scoreText(size));
}

/** A start or end anchor of "What moved": "75.1%", "$0.042", "1.2 s". */
export function anchorText(value, unit) {
  if (!Number.isFinite(value)) return "–";
  if (unit === "points") return `${(value * 100).toFixed(1)}%`;
  if (unit === "usd") return formatCost(value);
  if (unit === "ms") return formatLatency(value);
  if (unit === "count") return formatCount(value);
  return scoreText(value);
}

// Worse or better when a topic is served worse or better; volume when more
// or fewer people asked (one with none before, new or not, is all of it more).
function stepTone(item, step, { hib, mode }) {
  if (item.kind !== "others" && mode === "compare") {
    if (item.is_new || item.before === null) return "volume";
    const rate = Math.abs(item.parts?.rate ?? step);
    const volume = Math.abs(item.parts?.volume ?? 0);
    if (volume > rate) return "volume";
  }
  if (!step || hib == null) return "neutral";
  const up = step > 0;
  return up === hib ? "better" : "worse";
}

/**
 * The columns of the "What moved" waterfall, from the server's items and
 * extra: the start anchor, one step per named topic or the No problem found
 * pool (it has no topic, so no key of its own: "np"), one for Others (it
 * already holds every folded topic, so those never get a column of their
 * own), then the end anchor when the server sends one (pull mode has none).
 * Each column runs `from` one level `to` the next, in the step unit, and
 * carries `top` and `height` as shares of the chart's height, with the
 * anchors standing on a floor below the lowest level. Null without a start.
 *
 * `expand` opens Others: up to EXPANDED of its biggest folded topics get a
 * column of their own, and Others keeps what is left (or goes, with none).
 * In pull mode (no compare) every topic's bar starts at the project average
 * and runs to where the topic pulls it, so the bars diverge from one line.
 */
export const EXPANDED = 6;
export function waterfall(items, extra = {}, { expand = false } = {}) {
  const list = Array.isArray(items) ? items : [];
  const unit = extra?.step_unit ?? "points";
  const scale = anchorScale(unit);
  const mode = extra?.mode ?? "compare";
  const pull = mode === "pull";
  const direction = extra?.higher_is_better;
  const hib =
    stepsTakeSides(unit) && typeof direction === "boolean" ? direction : null;
  const startItem = list.find((item) => item.kind === "start");
  const endItem = list.find((item) => item.kind === "end");
  const startValue = extra?.start?.value ?? startItem?.value;
  if (!Number.isFinite(startValue)) return null;
  const folded = new Set(
    list
      .filter((item) => item.kind === "others")
      .flatMap((item) => item.children ?? []),
  );
  // Others opened: its biggest topics step out of it, in its place.
  const opened = expand
    ? list
        .filter((item) => item.topic_id && folded.has(item.topic_id))
        .filter((item) => Number.isFinite(Number(item.value)))
        .sort((a, b) => Math.abs(b.value) - Math.abs(a.value))
        .slice(0, EXPANDED)
    : [];
  const out = new Set(opened.map((item) => item.topic_id));
  const columns = [
    {
      kind: "start",
      key: "start",
      name: extra?.start?.label ?? startItem?.name ?? "Before",
      value: startValue,
      to: startValue * scale,
      tone: "anchor",
    },
  ];
  const base = startValue * scale;
  let level = base;
  const push = (item, step, kind, key, name) => {
    const from = pull ? base : level;
    level = pull ? base : level + step;
    columns.push({
      kind,
      key,
      name,
      item,
      value: step,
      from,
      to: pull ? base + step : level,
      tone: stepTone(item, step, { hib, mode }),
    });
  };
  for (const item of list) {
    const others = item.kind === "others";
    // The anchors and every folded topic have no column of their own.
    if (!others && (item.kind !== "topic" || folded.has(item.topic_id)))
      continue;
    const step = Number(item.value);
    if (!Number.isFinite(step)) continue;
    if (!others) {
      push(item, step, "step", item.topic_id ?? "np", item.name);
      continue;
    }
    for (const child of opened)
      push(child, Number(child.value), "step", child.topic_id, child.name);
    // Topics Others folds that the server did not list count as left too.
    const left =
      (item.children ?? []).filter((id) => !out.has(id)).length +
      Number(item.unlisted ?? 0);
    const rest = opened.reduce((sum, child) => sum - Number(child.value), step);
    if (!opened.length || left > 0)
      push(
        { ...item, kind: "others" },
        rest,
        "others",
        "others",
        opened.length ? `Everything else (${left})` : item.name,
      );
  }
  const endValue = extra?.end?.value ?? endItem?.value;
  if (endItem && Number.isFinite(endValue)) {
    columns.push({
      kind: "end",
      key: "end",
      name: extra?.end?.label ?? endItem.name ?? "After",
      value: endValue,
      to: endValue * scale,
      tone: "anchor",
    });
  }
  const levels = columns.flatMap((c) => [c.from ?? c.to, c.to]);
  const low = Math.min(...levels);
  const high = Math.max(...levels);
  const span = high - low || Math.max(Math.abs(high) * 0.1, 1);
  // The anchors stand on a floor below the lowest level, so a small change
  // stays readable; a rate never goes below 0.
  const floor = low >= 0 ? Math.max(0, low - span * 0.6) : low - span * 0.6;
  const ceiling = high + span * 0.08;
  const range = ceiling - floor;
  const y = (v) => (ceiling - v) / range;
  for (const column of columns) {
    if (column.from === undefined) {
      column.top = y(column.to);
      column.height = 1 - column.top;
    } else {
      column.top = y(Math.max(column.from, column.to));
      column.height = Math.abs(column.to - column.from) / range;
    }
  }
  // An axis that starts above 0 is zoomed: the anchors say so with a break.
  return { unit, mode, hib, columns, broken: floor > 0 };
}

const labelDay = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
export const shortDay = (day) =>
  Number.isFinite(Date.parse(day)) ? labelDay.format(new Date(day)) : "–";
/**
 * The days of a window, first to last: "Dec 22 – Dec 23", or "Dec 23" for one.
 * A window ends where its `end` begins, so at midnight the day before is its
 * last.
 */
export function windowDays(start, end) {
  const last = new Date(Date.parse(end) - 1);
  const [from, to] = [shortDay(start), shortDay(last)];
  return from === to ? from : `${from} – ${to}`;
}
/**
 * The days a chart draws, first to last: "Dec 15 to 26", "Nov 28 to Dec 11".
 * A daily chart's days are its own whatever the time range, so its caption
 * names them.
 */
export function drawnDays(first, last) {
  const [from, to] = [shortDay(first), shortDay(last)];
  if (from === to) return from;
  const [month, day] = to.split(" ");
  return `${from} to ${from.startsWith(`${month} `) ? day : to}`;
}

const dateOf = (row) => row.time?.slice(0, 10);
const DAY = 86400000;
const clock = new Intl.DateTimeFormat("en-GB", {
  hour: "2-digit",
  minute: "2-digit",
  timeZone: "UTC",
});
/**
 * One of a run of 24-hour days, for its bar's tooltip: its date, or the hours
 * it covers where they don't start at midnight ("Dec 22, 12:00 – Dec 23,
 * 12:00 UTC"). `startsAt` is when the first of `days` begins.
 */
export function daySpan(days, startsAt, i) {
  const first = Date.parse(startsAt);
  if (!Number.isFinite(first) || first % DAY === 0) return shortDay(days[i]);
  const at = (day) => {
    const time = new Date(first + day * DAY);
    return `${labelDay.format(time)}, ${clock.format(time)}`;
  };
  return `${at(i)} – ${at(i + 1)} UTC`;
}

// Always anchor relative dates at the end of the saved report, not today.
export function withinWindow(units, days, end, matches) {
  const until = Date.parse(end);
  const from = until - (days - 1) * DAY;
  const ids = matches && new Set(matches);
  return units.filter((row) => {
    if (ids && !ids.has(row.unit_id)) return false;
    if (!days) return true;
    const time = Date.parse(dateOf(row));
    return time >= from && time <= until;
  });
}

export function dimensions(run, units) {
  const list = [
    { id: "outcome", label: "Outcome", value: (u) => u.facets?.outcome },
    {
      id: "sentiment",
      label: "Sentiment",
      value: (u) => {
        const s = u.facets?.sentiment;
        return !s
          ? null
          : s <= 2
            ? "Negative"
            : s >= 4
              ? "Positive"
              : "Neutral";
      },
    },
    {
      id: "errors",
      label: "Errors",
      value: (u) =>
        u.metrics?.errors == null
          ? null
          : u.metrics.errors > 0
            ? "Error"
            : "No errors",
    },
    ...(run.settings?.attributes || [])
      .filter((a) => a?.key)
      .map(({ key }, i) => ({
        id: `attribute-${i}`,
        label: key.replaceAll("_", " "),
        value: (u) => u.facets?.attributes?.[key],
      })),
  ];
  return list.filter((field) => units.some((u) => field.value(u) != null));
}

const groupBy = (items, keyOf) => {
  const groups = new Map();
  for (const item of items) {
    const key = keyOf(item);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(item);
  }
  return groups;
};

// Bound the number of rendered columns, keeping counts for the long tail.
export function splitGroups(units, field) {
  if (!field) return [];
  const ranked = [...groupBy(units, field.value)].sort(
    (a, b) => b[1].length - a[1].length,
  );
  const top = ranked.slice(0, ranked.length > 6 ? 5 : 6).map(([key, rows]) => ({
    name:
      key == null || key === "" ? "Unknown" : String(key).replaceAll("_", " "),
    rows,
  }));
  if (ranked.length > 6)
    top.push({
      name: "Other",
      rows: ranked.slice(5).flatMap(([, rows]) => rows),
    });
  return top;
}

const measuredFacts = (rows, attrs) =>
  unitFacts(rows, {
    withOutcomes: rows.some((u) => Boolean(u.facets?.outcome)),
    attributes: attrs,
  });

// A version's first appearance in this sample is observable. It is
// not necessarily the deployment time and does not establish causality.
// Bound this preview to a small number of versions and count sessions using
// their recorded version, even when old and new releases overlap.
export function versionCohorts(rows, attributes) {
  const fields = attributes
    .map((a) => a?.key)
    .filter((key) =>
      /^(prompt|model|agent|service)[_ .-]version$|^model$|^code_sha$/i.test(
        key,
      ),
    )
    .sort((a, b) => Number(a === "code_sha") - Number(b === "code_sha"));
  for (const key of fields) {
    const groups = new Map();
    let complete = true;
    for (const row of rows) {
      const raw = row.facets?.attributes?.[key];
      const date = typeof row.time === "string" ? dateOf(row) : null;
      if (
        !(typeof raw === "string" || Number.isFinite(raw)) ||
        !String(raw).trim() ||
        !/^\d{4}-\d{2}-\d{2}$/.test(date) ||
        !Number.isFinite(Date.parse(date))
      ) {
        complete = false;
        break;
      }
      const value = String(raw).trim();
      const group = groups.get(value) ?? {
        value,
        date,
        last: date,
        sessions: 0,
        rated: 0,
        resolved: 0,
      };
      if (date < group.date) group.date = date;
      if (date > group.last) group.last = date;
      group.sessions += 1;
      if (row.facets.outcome) group.rated += 1;
      if (row.facets.outcome === "resolved") group.resolved += 1;
      groups.set(value, group);
      if (groups.size > 3) break;
    }
    if (!complete || groups.size < 2 || groups.size > 3) continue;
    const ordered = [...groups.values()].sort((a, b) =>
      a.date.localeCompare(b.date),
    );
    if (new Set(ordered.map((group) => group.date)).size !== groups.size)
      continue;
    const type = key.split(/[_ .-]/)[0];
    const name = type[0].toUpperCase() + type.slice(1);
    return ordered.map(({ value, date, last, sessions, resolved, rated }) => ({
      key,
      date,
      last,
      sessions,
      label: `${name} ${key === "code_sha" ? value.slice(0, 10) : value}`,
      resolution: rated === sessions ? resolved / sessions : null,
    }));
  }
  return [];
}

export function versionMarker(rows, attributes) {
  const next = versionCohorts(rows, attributes)[1];
  return next ? { date: next.date, label: next.label, key: next.key } : null;
}

// Prefer the saved aggregates. A missing or partial units read may never
// silently shrink the report or change its denominator.
export function exploreData({
  overview,
  config,
  run,
  units,
  measureId,
  subset,
  baseline,
  splitId,
  days = 0,
}) {
  const { lens } = overview;
  const raw = run.result?.categories ?? [];
  const parent = new Map(raw.map((c) => [c.id, c.parent_id]));
  const byTopic = (u) => u.category_id || parent.get(u.sub_category_id);
  const attrs = run.settings?.attributes || [];
  const stats = new Map(raw.map((c) => [c.id, factsFromStats(c.stats)]));
  const whole =
    units && units.length === overview.totals.sessions ? units : null;
  const selected = whole && (subset ?? whole);
  const groups = groupBy(selected ?? [], byTopic);
  const scoped =
    subset && whole
      ? topicsFromUnits(lens, config, run, whole, {
          unitIds: selected.map((u) => u.unit_id),
          measureId,
        })
      : overview;
  const topics = scoped.topics.map((t) => ({
    ...t,
    facts: t.facts ?? stats.get(t.id) ?? {},
  }));
  const extra = new Set(["latency_p95", "negative_share"]);
  if (whole) {
    for (const topic of topics) {
      const rows = groups.get(topic.id) ?? [];
      if (!rows.length || topic.sessions !== rows.length) continue;
      const facts = measuredFacts(rows, attrs);
      topic.facts = {
        ...topic.facts,
        latency: { ...topic.facts.latency, p95: facts.latency.p95 },
        sentiment: facts.sentiment ?? topic.facts.sentiment,
        daily: facts.daily,
      };
    }
  }
  const measures = measuresFor(lens, run).filter((m) =>
    topics.some((t) => Number.isFinite(m.value(t.facts))),
  );
  const measure =
    measures.find((m) => m.id === measureId) ??
    measures.find((m) => m.id === measureFor(lens, null, run).id) ??
    measures[0] ??
    measureFor(lens, null, run);
  const totals = scoped.totals.facts ?? factsFromStats(run.result?.totals);
  const model = compareOverview(
    {
      ...scoped,
      measure: measureHeader(measure),
      topics: topics.map((t) => ({
        ...t,
        measure: { ...t.measure, value: measure.value(t.facts) },
      })),
      totals: { ...scoped.totals, measure: { value: measure.value(totals) } },
    },
    run,
    extra.has(measure.id) ? null : baseline,
  );
  // Apply the floor to the population actually selected by date and
  // Observe filters. A local find only narrows the list of topic names.
  const splitBlocked = Boolean(selected && selected.length < FLOOR_SESSIONS);
  const fields = splitBlocked ? [] : dimensions(run, selected ?? []);
  const field = fields.find((f) => f.id === splitId);
  const splits = splitGroups(selected ?? [], field).map(({ name, rows }) => ({
    name,
    byTopic: groupBy(rows, byTopic),
  }));
  const result = model.topics.map((topic) => {
    const rows = groups.get(topic.id) ?? [];
    const end = Date.parse(topic.sparkline.at(-1)?.date);
    const visible = (day) =>
      !days ||
      (Date.parse(day) >= end - (days - 1) * DAY && Date.parse(day) <= end);
    const sparkline = topic.sparkline.filter((p) => visible(p.date));
    const byDay = groupBy(
      rows.filter((u) => dateOf(u) && visible(dateOf(u))),
      dateOf,
    );
    const daily = [...byDay]
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([date, members]) => ({
        date,
        sessions: members.length,
        value: measure.value(measuredFacts(members, attrs)),
      }));
    const cells = splits.map((split) => {
      const members = split.byTopic.get(topic.id);
      return members
        ? {
            n: members.length,
            value: measure.value(measuredFacts(members, attrs)),
          }
        : null;
    });
    return {
      ...topic,
      sparkline,
      daily,
      cells,
      marker: versionMarker(rows, attrs),
    };
  });
  return {
    ...model,
    topics: result,
    measures,
    fields,
    splitBlocked,
    splits: splits.map((s) => s.name),
  };
}

// The sessions a topic needs before its share leads the page, as the server's
// cards ask for (changes.py MIN_N).
const ENOUGH_SESSIONS = 30;

// Deterioration weighted by exposure first. With no comparable readings,
// focus on the largest number of sessions still needing help. A topic of a
// handful of sessions never comes before one with enough to tell.
export function highlights(topics, measure) {
  const few = (t) => Number(t.sessions < ENOUGH_SESSIONS);
  const direction =
    measure.higher_is_better == null ? 0 : measure.higher_is_better ? -1 : 1;
  const loss = (t) =>
    Math.max(0, direction * (t.measure.delta || 0)) * t.sessions;
  const unresolved = (t) =>
    (t.outcomes?.unresolved ?? 0) + (t.outcomes?.escalated ?? 0);
  const ranked = [...topics].sort(
    (a, b) =>
      few(a) - few(b) ||
      loss(b) - loss(a) ||
      unresolved(b) - unresolved(a) ||
      b.sessions - a.sessions,
  );
  const lead = ranked[0];
  const rest = ranked.slice(1);
  const newTopic = rest.find((t) => t.chips.includes("new"));
  const other =
    newTopic ?? [...rest].sort((a, b) => b.sessions - a.sessions)[0];
  return [lead, other, rest.find((t) => t !== other)].filter(Boolean);
}
