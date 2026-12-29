import { formatCount } from "src/sections/projects/Insights/insightsFormat";

// The map's group panel and selection, as plain data: the words its rows
// say, what a set of dots holds, the dots a lasso or box takes, and the
// seeds Ask, Reports and Observe open with. Nothing here draws.

const BAD = new Set(["unresolved", "escalated"]);
// Edits take at most this many units at once (the server's own limit).
export const MAX_EDIT_IDS = 500;
// A real difference in "What stands out": 5 points, here against overall.
const FLAT = 0.05;
// Reports reads a sample of at most this many from a selection.
export const REPORT_SAMPLE = 300;
// "Open in Sessions" from a selection opens its topic when this share of
// the selection is in it.
export const MOSTLY_ONE = 0.6;
// The most ids an Observe list filter takes ("session_id is one of"): a
// map selection opens by id only up to this many dots.
export const MAP_ID_LINK_MAX = 64;

const weight = (p) => (Number.isFinite(p.sessions) ? p.sessions : 1);

export const pct = (x) => `${Math.round((Number(x) || 0) * 100)}%`;

/** One spelling per attribute value, as the server spells it. */
export function valueKey(value) {
  if (value === true) return "true";
  if (value === false) return "false";
  return String(value);
}

/**
 * A value's share of the whole map this week, weighted by the units each
 * dot stands for: the one "overall" every row of the panel compares with.
 */
export function overallShare(points, key, value) {
  let all = 0;
  let holding = 0;
  const wanted = valueKey(value);
  for (const p of points) {
    const w = weight(p);
    all += w;
    const v = p.attrs?.[key];
    if (v != null && typeof v !== "object" && valueKey(v) === wanted)
      holding += w;
  }
  return all ? holding / all : 0;
}

/**
 * A group's share of all units this week: the server's, else from the total
 * (`sessions` of it); null where neither is known. Where AI falls short draws
 * only sessions a topic holds, so its groups' own shares are of those: this
 * one is of every session, as the table's is.
 */
export function shareOfAll(topic, { lens, meta = {}, sessions }) {
  if (lens === "short" && meta.total_all > 0)
    return Number.isFinite(topic?.size) ? topic.size / meta.total_all : null;
  if (Number.isFinite(topic?.share)) return topic.share;
  return meta.total > 0 ? sessions / meta.total : null;
}

export const attrValueName = (row) => String(row.v_label ?? row.v ?? "");

/**
 * A value that says what it is: "Prompt v2.4" already does; a bare "plus"
 * takes its attribute's name first ("Plan tier plus").
 */
export function namedValue(row) {
  const name = attrValueName(row);
  const label = String(row.label ?? "").trim();
  const first = label.split(/\s+/)[0]?.toLowerCase();
  if (!label || !first || name.toLowerCase().includes(first)) return name;
  return `${label} ${name}`;
}

/** "Prompt v2.4 · 100% here vs 86% overall". */
export const factText = (row, overall) =>
  `${attrValueName(row)} · ${pct(row.share)} here vs ${pct(overall)} overall`;

// The groupings: a failing part named after a group of one is not an
// attribute.
const GROUPINGS = new Set(["want", "short", "feel", "did"]);

/**
 * A failing part's fact line: the attribute that sets it apart ("Prompt
 * v2.4 · 96% here vs 85% overall"), the one on nearly all of it first, as
 * the map's own why line picks. A part named after a group of the paired
 * grouping would only restate its name, so that row never says it; a row
 * with no overall share has nothing to say against.
 */
export function partFact(lobe) {
  const restates = (row) =>
    GROUPINGS.has(row.key) || String(row.v_label ?? "") === lobe.name;
  const rows = (lobe?.top_attrs ?? []).filter(
    (row) => row && !restates(row) && Number.isFinite(row.overall),
  );
  const pure = rows
    .filter((row) => (row.share ?? 0) >= 0.9)
    .sort((a, b) => (b.share ?? 0) - (a.share ?? 0));
  return pure[0] ?? rows[0] ?? null;
}

// The base rate a "Fails N×" ratio is taken against at the least (the
// server's REST_FLOOR): a rarer base reads "<2%", so the ratio and the
// rates it is made of agree.
const FAIL_BASE_FLOOR = 0.02;

/** "Fails 3.2× · 40% vs 12%"; "Fails 23× · 45% vs <2%" on a rare base. */
export function failText(row) {
  const rest = row.bad_rest || 0;
  const x = (row.bad_here || 0) / Math.max(rest, FAIL_BASE_FLOOR);
  const times = x >= 10 ? Math.round(x) : Math.round(x * 10) / 10;
  const base = rest < FAIL_BASE_FLOOR ? "<2%" : pct(rest);
  return `Fails ${times}× · ${pct(row.bad_here)} vs ${base}`;
}

/**
 * What stands out, as the panel shows it: at most three values, a value
 * failing more first, each a real difference against the whole map (five
 * points or more); the value the failing part below already names is not
 * repeated.
 */
export function standingRows(rows, overallOf, skip = null) {
  const named = (row) =>
    Boolean(skip) &&
    row.key === skip.key &&
    valueKey(row.v) === valueKey(skip.v);
  const differs = (row) =>
    row.kind === "fails" || Math.abs(row.share - overallOf(row)) >= FLAT;
  const fails = (row) => (row.kind === "fails" ? 1 : 0);
  return (rows ?? [])
    .filter((row) => !named(row) && differs(row))
    .sort((a, b) => fails(b) - fails(a))
    .slice(0, 3);
}

/**
 * Keys typed in a menu's search field stay in the field (the menu would
 * jump to an item starting with that letter), except Escape, which closes
 * the menu.
 */
export function keepTyping(event) {
  if (event.key !== "Escape") event.stopPropagation();
}

/** A member's line, short enough for the panel: no order numbers. */
export const memberText = (summary) =>
  String(summary || "")
    .replace(/ for RO-\d+/g, "")
    .replace(/RO-\d+/g, "the order");

/** The panel's chip for a group, from the map's own facts. */
export function groupChip(topic) {
  const flags = topic.flags ?? {};
  if (topic.kind === "emerging") return "Suggested";
  if (topic.kind === "added" || flags.sorting) return "Sorting";
  if (topic.kind === "behaviour" || topic.lens === "did") return "Map only";
  if (flags.new) return "New";
  if (flags.no_tool) return "No tool";
  if (flags.hidden) return "Hidden";
  return null;
}

/**
 * A group's change in size against last week, or null when flat, or when it
 * only has more than in the part of last week there is (`part_before`).
 */
export function sizeChange(topic) {
  const { size, prevSize, flags } = topic;
  if (flags?.new) return { label: "New", dir: "new" };
  if (!Number.isFinite(size) || !(prevSize > 0)) return null;
  const change = (size - prevSize) / prevSize;
  if (Math.abs(change) < 0.005 || (change > 0 && flags?.part_before))
    return null;
  return {
    label: `${change > 0 ? "+" : "−"}${Math.round(Math.abs(change) * 100)}%`,
    dir: change > 0 ? "up" : "down",
  };
}

/** The share of a mix that ended badly (unresolved or escalated). */
export function badShare(mix) {
  if (!mix) return 0;
  let all = 0;
  let bad = 0;
  for (const [key, n] of Object.entries(mix)) {
    all += Number(n) || 0;
    if (BAD.has(key)) bad += Number(n) || 0;
  }
  return all ? bad / all : 0;
}

/**
 * Whether a group's change in size is a worry: it grew by the one rule every
 * page says it by (`flags.grew`, against the others), and half of it or
 * more ended badly (`badShare`).
 */
export const worseGrowth = (topic, bad) =>
  Boolean(topic.flags?.grew) && bad >= 0.5;

// The share of a selection one group must hold for "mostly <group>".
const MOSTLY = 0.5;

/**
 * Where a selection lies, from its read's groups (largest first): "mostly
 * Refund status" when one group holds half of it or more, Other included,
 * else "across 3 topics" ("behaviours" on What the AI did), as
 * mapdata.js summarizeRaw words it. Null before the read lands.
 */
export function selectionWhere(clusters, lens) {
  const lead = clusters?.[0];
  if (!lead) return null;
  if (lead.share >= MOSTLY && lead.name) return `mostly ${lead.name}`;
  const noun = lens === "did" ? "behaviours" : "topics";
  return `across ${clusters.length} ${noun}`;
}

/**
 * What some dots hold: the units they stand for, the groups they fall in
 * (most first), their outcomes and the share that failed.
 */
export function summarizeDots(points, nameOf = (id) => id) {
  const mix = { resolved: 0, partial: 0, escalated: 0, unresolved: 0 };
  const by = new Map();
  let sessions = 0;
  for (const p of points) {
    const w = weight(p);
    sessions += w;
    if (p.outcome in mix) mix[p.outcome] += w;
    const id = p.source?.id ?? p.clusterId;
    by.set(id, (by.get(id) ?? 0) + w);
  }
  const groups = [...by]
    .map(([id, n]) => ({
      id,
      name: nameOf(id),
      sessions: n,
      share: n / sessions,
    }))
    .sort((a, b) => b.sessions - a.sessions);
  return {
    dots: points.length,
    sessions: Math.round(sessions),
    mix,
    bad: badShare(mix),
    groups,
    top: groups[0] ?? null,
  };
}

// ─── Lasso and box ──────────────────────────────────────────────────────────
/** Whether a screen point lies inside a closed polygon (even-odd rule). */
export function insidePolygon(point, polygon) {
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i, i += 1) {
    const a = polygon[i];
    const b = polygon[j];
    if (
      a.y > point.y !== b.y > point.y &&
      point.x < ((b.x - a.x) * (point.y - a.y)) / (b.y - a.y) + a.x
    )
      inside = !inside;
  }
  return inside;
}

/**
 * The ids of the projected dots a freehand lasso takes. A screen-space
 * selection reaches through depth: in 3D it takes the dots behind too.
 */
export function pointsInLasso(projected, polygon) {
  if (!polygon || polygon.length < 3) return new Set();
  const ids = [];
  for (const group of projected) {
    for (const p of group.points) {
      if (insidePolygon(p, polygon)) ids.push(p.id);
    }
  }
  return new Set(ids);
}

/** A selection after a gesture: Shift adds to the dots already chosen. */
export function joinSelection(current, ids, add) {
  if (!add || !current?.size) return ids;
  const next = new Set(current);
  ids.forEach((id) => next.add(id));
  return next;
}

/**
 * The failing part a selection still is, whole (`{size, mix}` as its box
 * counts it), or null once dots were added or a new selection made: then
 * the dots' own weights count it.
 */
export function wholePart(picked, part) {
  if (!picked?.size || !part?.ids || picked.size !== part.ids.size) return null;
  for (const id of part.ids) if (!picked.has(id)) return null;
  return { size: part.size, mix: part.mix };
}

// ─── Hand-offs ──────────────────────────────────────────────────────────────
const handed = (points) =>
  points.slice(0, 5000).map((p) => ({ id: p.id, time: "", user_id: "" }));

const counted = (n, unit) =>
  `${formatCount(n)} ${n === 1 ? unit.one : unit.many}`;

// The units the dots stand for (each dot may stand for many), never fewer
// than the dots themselves.
const representedBy = (points) =>
  Math.max(points.length, summarizeDots(points).sessions);

/**
 * Ask about some dots: a yes/no question for each unit handed over. The
 * dots are a sample of the selection, so Ask counts the units handed over,
 * and the label names the selection they were drawn from ("Map selection of
 * 38,891 sessions") where the dots stand for more.
 */
export function mapAskSeed({ points, unit, question, back, summary }) {
  const total = representedBy(points);
  return {
    unit: unit.key,
    population: handed(points),
    // Ask counts the units itself ("432 selected sessions from Map
    // selection of 38,891 sessions"): the label names where they came from.
    label:
      total > points.length
        ? `Map selection of ${counted(total, unit)}`
        : "Map selection",
    source: summary ? `Topics map: ${summary}` : "Topics map",
    back,
    questions: [{ question, answerType: "yes_no" }],
  };
}

/**
 * Ask about a whole topic: the server finds its units in the window, so no
 * list of ids caps how many it reads.
 */
export function topicAskSeed({ topic, lens, unit, window, question, back }) {
  return {
    unit: unit.key,
    topic: {
      lens,
      topicId: topic.topic_id,
      name: topic.name,
      total: topic.size,
    },
    dateOption: "Custom",
    window,
    label: topic.name,
    source: "Topics map",
    back,
    questions: [{ question, answerType: "yes_no" }],
  };
}

/**
 * A new report over some dots: what the units they stand for have in
 * common, read from a sample of up to REPORT_SAMPLE of them ("Map selection
 * · 129 of 11,584 sessions").
 */
export function mapReportSeed({ points, unit, back }) {
  const read = Math.min(points.length, REPORT_SAMPLE);
  const total = representedBy(points);
  return {
    unit: unit.key,
    population: handed(points).slice(0, REPORT_SAMPLE),
    // How many the selection holds: the rows handed over are a sample of
    // it, so the report's sample never reads as "all" of it.
    represents: total,
    question: `What do these ${counted(total, unit)} have in common?`,
    label:
      total > read
        ? `Map selection · ${formatCount(read)} of ${counted(total, unit)}`
        : `Map selection · ${counted(read, unit)}`,
    source: "Topics map",
    back,
  };
}

/**
 * The group most of a selection is in, its share and how many of the
 * selected units it holds.
 */
export function selectionTop(points) {
  const sum = summarizeDots(points);
  const top = sum.top;
  return {
    id: top?.id ?? null,
    share: top?.share ?? 0,
    inTop: Math.round(top?.sessions ?? 0),
    sessions: sum.sessions,
    groups: sum.groups.length,
  };
}
