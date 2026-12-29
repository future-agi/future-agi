// How the conversation map colours its dots (Colour by) and what its legend
// lists. Colours come from the theme: the data palette for groups and
// values, status colours for outcomes, feelings and failing parts, and the
// discovery colour for suggested groups only.
import { seriesColor } from "src/theme/data-colors";
import { windowDates } from "./mapLayers";

// A group is painted with what a good part of it did, not all of it. The map's
// answer counts the sessions that failed quietly, so the legend says that its
// colour is of groups.
export const REGION_LABELS = {
  failed_quietly: "Groups where many failed quietly",
  loops: "Loops",
  dead_ends: "Dead ends",
  hand_over: "Hand-over",
  worked: "Worked",
};
const REGION_TIPS = {
  failed_quietly: (unit) =>
    `In these groups many ${unit} failed and no error was logged, not all of them`,
};
export const FEELING_LABELS = {
  satisfied: "Satisfied",
  neutral: "Neutral",
  confused: "Confused",
  frustrated: "Frustrated",
};
export const OUTCOME_KEYS = ["resolved", "partial", "escalated", "unresolved"];
const OUTCOME_WORDS = {
  resolved: "Resolved",
  partial: "Partly",
  escalated: "Escalated",
  unresolved: "Unresolved",
  unclear: "Unclear",
};
// The categorical order of the design: a strong change of hue between
// neighbours (blue, orange, teal, pink, lime, amber). Violet is kept for
// suggested groups and grey for Other.
const CATEGORY_ORDER = [1, 5, 2, 4, 6, 3];
const OTHER_INDEX = 7;
const TOP_VALUES = 6;
const STORY_MIN = 30;
export const DAY_STEPS = 14;

const LENS_TOPIC_LABEL = {
  want: "Topic",
  short: "Topic",
  feel: "Feeling",
  did: "Behaviour",
};

export function mapColors(theme) {
  const { status } = theme.palette;
  return {
    outcome: {
      resolved: status.success.solid,
      partial: status.success.border,
      escalated: status.warning.solid,
      unresolved: status.danger.solid,
      unclear: status.neutral.border,
    },
    feeling: {
      satisfied: status.success.solid,
      neutral: status.neutral.solid,
      confused: status.warning.solid,
      frustrated: status.danger.solid,
    },
    region: {
      worked: status.success.solid,
      failed_quietly: status.danger.solid,
      loops: seriesColor(theme, 1),
      dead_ends: seriesColor(theme, 4),
      hand_over: status.warning.solid,
    },
    suggested: status.discovery.solid,
    other: seriesColor(theme, OTHER_INDEX),
    failing: status.danger.solid,
    // Context dots (nearby topics, the day ramp's first day) stay visible
    // on a dark surface too.
    context:
      theme.palette.mode === "dark"
        ? status.neutral.solid
        : status.neutral.border,
    ramp: seriesColor(theme, 0),
    // The open group's outline: the selection border, which on a dark
    // surface reads as the first chart colour (the design's map selection).
    selected:
      theme.palette.mode === "dark"
        ? seriesColor(theme, 0)
        : theme.palette.border.selected,
  };
}

// The feeling most of a group's dots end with: a feeling's own colour.
function feelingOf(group) {
  const counts = {};
  for (const p of group.points) {
    if (p.feeling) counts[p.feeling] = (counts[p.feeling] ?? 0) + 1;
  }
  return Object.keys(counts).sort((a, b) => counts[b] - counts[a])[0] ?? null;
}

// A group's own colour under "Colour by Topic": violet for a suggestion,
// grey for Other and hidden topics, the feeling's colour on the feelings
// map, the region's on the What the AI did map (so colour and region never
// disagree), else the server's categorical colour, which neighbours never
// share.
export function groupColor(group, lens, theme, colors = mapColors(theme)) {
  const { kind, flags = {}, region } = group.topic;
  if (kind === "emerging") return colors.suggested;
  if (kind === "other" || flags.hidden) return colors.other;
  if (lens === "feel") {
    const feeling = feelingOf(group);
    if (colors.feeling[feeling]) return colors.feeling[feeling];
  }
  if (lens === "did" && colors.region[region]) return colors.region[region];
  return seriesColor(theme, group.index);
}

export function colorOptions(lens, attrKeys = [], topicPage = false) {
  const options = [
    topicPage
      ? { id: "subtopic", label: "Subtopic" }
      : { id: "topic", label: LENS_TOPIC_LABEL[lens] ?? "Topic" },
    { id: "outcome", label: "How it ended" },
  ];
  if (lens === "feel")
    options.push({ id: "sentiment", label: "How they felt" });
  if (attrKeys.length)
    options.push({
      id: "attr",
      label: "Any attribute…",
      detail: "Colour by a recorded value",
    });
  options.push({ id: "day", label: "Day" });
  return options;
}

export const attrName = (key) => {
  const tail = String(key).split(".").pop().replace(/_/g, " ").trim();
  return tail ? tail.charAt(0).toUpperCase() + tail.slice(1) : String(key);
};

// "Prompt v2.4", "Agent 1.9", "Spanish": how a value reads in a legend and
// a dot's card.
export function valueLabel(key, value) {
  if (value == null) return "Not set";
  const text = String(value);
  if (key === "prompt_version") return `Prompt ${text}`;
  if (key === "gen_ai.agent.version" || key === "agent_version")
    return `Agent ${text}`;
  if (key === "gen_ai.voice.tts.model") return `Voice ${text}`;
  return text;
}

/** A recorded value as a chip: "Prompt v2.4" when its label already names
 * the attribute (never "Prompt version: Prompt v2.4"), else
 * "Country: Canada". */
export function attrChip(key, value) {
  const label = valueLabel(key, value);
  if (value != null && label !== String(value)) return label;
  return `${attrName(key)}: ${label}`;
}

/** The attributes the map's story is told in, first first: the server's
 * list, else its one story attribute. */
export function storyKeys(meta) {
  if (Array.isArray(meta?.story_keys) && meta.story_keys.length)
    return meta.story_keys;
  return meta?.story_key ? [meta.story_key] : [];
}

// The value a dot's card names: the one being coloured, else the
// project's story attribute (Prompt v2.4, a repo language).
export function pointValue(point, scale, storyKey) {
  if (scale?.describe) return scale.describe(point);
  const value = storyKey ? point.attrs?.[storyKey] : null;
  return value == null ? null : valueLabel(storyKey, value);
}

const allPoints = (groups) => groups.flatMap((g) => g.points);
const weight = (p) => (Number.isFinite(p.sessions) ? p.sessions : 1);
const bad = (p) => p.outcome === "unresolved" || p.outcome === "escalated";

// The value of the story attribute that fails the most against the rest
// (at least 30 dots): Prompt v2.4, a repo language, a caller language.
export function storyValue(points, key) {
  if (!key) return null;
  const byValue = new Map();
  for (const p of points) {
    const v = p.attrs?.[key];
    if (v == null) continue;
    const row = byValue.get(String(v)) ?? { n: 0, bad: 0 };
    row.n += 1;
    row.bad += bad(p) ? 1 : 0;
    byValue.set(String(v), row);
  }
  const total = [...byValue.values()].reduce(
    (sum, r) => ({ n: sum.n + r.n, bad: sum.bad + r.bad }),
    { n: 0, bad: 0 },
  );
  let best = null;
  let gap = 0;
  for (const [value, row] of byValue) {
    const rest = total.n - row.n;
    if (row.n < STORY_MIN || rest <= 0) continue;
    const g = row.bad / row.n - (total.bad - row.bad) / rest;
    if (g > gap) {
      best = value;
      gap = g;
    }
  }
  return best;
}

const quantile = (sorted, q) =>
  sorted[Math.floor(q * (sorted.length - 1))] ?? 0;
const short = (n) =>
  Math.abs(n) >= 100 ? String(Math.round(n)) : String(Number(n.toPrecision(2)));

function attrScale(groups, key, story, colors, theme) {
  const points = allPoints(groups);
  const values = points.map((p) => p.attrs?.[key]).filter((v) => v != null);
  const numeric =
    values.length > 0 &&
    values.every((v) => Number.isFinite(Number(v)) && v !== "") &&
    new Set(values.map(String)).size > TOP_VALUES + 1;
  if (numeric) {
    const sorted = values.map(Number).sort((a, b) => a - b);
    const [q1, q2, q3] = [0.25, 0.5, 0.75].map((q) => quantile(sorted, q));
    const stepOf = (p) => {
      const v = Number(p.attrs?.[key]);
      if (p.attrs?.[key] == null || !Number.isFinite(v)) return null;
      return v < q1 ? 0 : v < q2 ? 1 : v < q3 ? 2 : 3;
    };
    const labels = [
      `< ${short(q1)}`,
      `${short(q1)}–${short(q2)}`,
      `${short(q2)}–${short(q3)}`,
      `> ${short(q3)}`,
    ];
    const items = labels.map((label, i) => ({
      value: i,
      label,
      color: mixColor(colors.context, colors.ramp, i / 3),
    }));
    return {
      kind: "category",
      items,
      valueOf: stepOf,
      colorOf: (p) => {
        const step = stepOf(p);
        return step == null ? colors.other : items[step].color;
      },
      describe: (p) =>
        p.attrs?.[key] == null ? null : `${attrName(key)} ${p.attrs[key]}`,
    };
  }
  const tally = new Map();
  for (const p of points) {
    const v = p.attrs?.[key];
    const id = v == null ? "__unset" : String(v);
    tally.set(id, (tally.get(id) ?? 0) + weight(p));
  }
  const order = [...tally.keys()].sort((a, b) => tally.get(b) - tally.get(a));
  const colorFor = new Map();
  const fade = new Set();
  let top;
  if (story != null && tally.has(story)) {
    // The story value gets orange against blue for the biggest other value;
    // the rest fade to the context grey.
    const next = order.find((v) => v !== story && v !== "__unset");
    top = [story, ...(next != null ? [next] : [])];
    top = [...top, ...order.filter((v) => !top.includes(v))];
    top.forEach((v, i) => {
      const color =
        i === 0
          ? seriesColor(theme, 5)
          : i === 1
            ? seriesColor(theme, 1)
            : colors.context;
      colorFor.set(v, color);
      if (i > 1) fade.add(v);
    });
  } else {
    top = order.slice(0, TOP_VALUES);
    top.forEach((v, i) =>
      colorFor.set(v, seriesColor(theme, CATEGORY_ORDER[i])),
    );
  }
  const items = top.map((v) => ({
    value: v,
    label: v === "__unset" ? "Not set" : valueLabel(key, v),
    color: colorFor.get(v),
    sessions: Math.round(tally.get(v)),
    story: v === story,
    fade: fade.has(v),
  }));
  if (story == null && order.length > TOP_VALUES)
    items.push({
      value: "__other",
      label: "Other",
      color: colors.other,
      sessions: Math.round(
        order.slice(TOP_VALUES).reduce((s, v) => s + tally.get(v), 0),
      ),
    });
  const valueOf = (p) => {
    const v = p.attrs?.[key];
    const id = v == null ? "__unset" : String(v);
    return colorFor.has(id) ? id : "__other";
  };
  return {
    kind: "category",
    items,
    valueOf,
    colorOf: (p) => colorFor.get(valueOf(p)) ?? colors.other,
    describe: (p) =>
      p.attrs?.[key] == null ? null : valueLabel(key, p.attrs[key]),
  };
}

// A topic page colours its topic's dots by subtopic (the biggest six, the
// failing part's first, so it gets the strongest hue) and leaves the
// nearby topics in the context grey.
function subtopicScale(groups, focus, colors, theme) {
  const own = groups.find((g) => g.topic.id === focus);
  const tally = new Map();
  const failing = new Map();
  const parts = new Map();
  let none = false;
  for (const p of own?.points ?? []) {
    const id = p.subtopic?.id;
    if (!id) {
      none = true;
      continue;
    }
    parts.set(id, p.subtopic);
    tally.set(id, (tally.get(id) ?? 0) + weight(p));
    if (p.lobeId) failing.set(id, (failing.get(id) ?? 0) + 1);
  }
  const order = [...tally.keys()].sort((a, b) => tally.get(b) - tally.get(a));
  const byFailing = [...failing.keys()];
  byFailing.sort((a, b) => failing.get(b) - failing.get(a));
  const first = byFailing[0];
  if (first) order.splice(0, 0, ...order.splice(order.indexOf(first), 1));
  const hue = (i) => seriesColor(theme, CATEGORY_ORDER[i]);
  const top = order.slice(0, TOP_VALUES);
  const colorFor = new Map(top.map((id, i) => [id, hue(i)]));
  // The names on the map are black: which colour is which is said here.
  const items = top.map((id) => ({
    value: id,
    label: parts.get(id).name,
    color: colorFor.get(id),
    // The week's own count, where the server sends it.
    sessions: parts.get(id).sessions,
  }));
  if (top.length && (none || order.length > top.length))
    items.push({ value: "__other", label: "Other", color: colors.other });
  return {
    id: "subtopic",
    kind: "subtopic",
    items,
    valueOf: (p) => {
      if (p.source?.id !== focus) return null;
      return colorFor.has(p.subtopic?.id) ? p.subtopic.id : "__other";
    },
    colorOf: (p, g) => {
      if ((g?.topic.id ?? p.source?.id) !== focus) return colors.context;
      return colorFor.get(p.subtopic?.id) ?? colors.other;
    },
  };
}

// A colour part way from `from` to `to` (hex colours), for the day ramp
// and number ranges.
export function mixColor(from, to, t) {
  const read = (hex) => {
    const m = /^#?([0-9a-f]{6})$/i.exec(String(hex).trim());
    if (!m) return null;
    const n = parseInt(m[1], 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  };
  const a = read(from);
  const b = read(to);
  if (!a || !b) return t < 0.5 ? from : to;
  const k = Math.max(0, Math.min(1, t));
  const c = a.map((v, i) => Math.round(v + (b[i] - v) * k));
  return `#${c.map((v) => v.toString(16).padStart(2, "0")).join("")}`;
}

/**
 * The colouring for one "Colour by" choice. `kind` is "group" (each group
 * its own colour), "category" (legend items, each isolatable) or "ramp"
 * (a gradient from the first to the last day). `colorOf(point, group)`
 * colours a dot and `valueOf(point)` names its legend item.
 */
export function mapScale({ colorBy, lens, groups, theme, meta = {}, focus }) {
  const colors = mapColors(theme);
  const byGroup = new Map(
    groups.map((g) => [g.topic.id, groupColor(g, lens, theme, colors)]),
  );
  // On a topic page the nearby topics stay in the context grey.
  if (focus) {
    for (const g of groups) {
      if (g.topic.id !== focus) byGroup.set(g.topic.id, colors.context);
    }
  }
  const group = {
    id: "topic",
    kind: "group",
    items: [],
    valueOf: (p) => p.source?.id ?? null,
    colorOf: (p, g) => byGroup.get(g?.topic.id ?? p.source?.id) ?? colors.other,
    groupColor: (g) => byGroup.get(g.topic.id) ?? colors.other,
  };
  if (colorBy === "subtopic" && focus)
    return { ...group, ...subtopicScale(groups, focus, colors, theme) };
  // Coloured by anything else, the groups are only places: their own colours
  // would be colours the legend doesn't name. Violet stays for a suggestion.
  const places = {
    ...group,
    groupColor: (g) =>
      g.topic.kind === "emerging" ? colors.suggested : colors.other,
  };
  if (colorBy === "outcome") {
    const labels = meta.outcome_labels ?? {};
    // A session whose end the reading could not tell is drawn grey.
    const unclear = allPoints(groups).some((p) => p.outcome === "unclear");
    const keys = unclear ? [...OUTCOME_KEYS, "unclear"] : OUTCOME_KEYS;
    return {
      ...places,
      id: "outcome",
      kind: "category",
      items: keys.map((key) => ({
        value: key,
        label: labels[key] ?? OUTCOME_WORDS[key],
        color: colors.outcome[key],
        tip:
          key === "unclear" ? "The reading could not tell how it ended" : null,
      })),
      valueOf: (p) => p.outcome,
      colorOf: (p) => colors.outcome[p.outcome] ?? colors.outcome.unclear,
    };
  }
  if (colorBy === "sentiment" && lens === "feel") {
    return {
      ...places,
      id: "sentiment",
      kind: "category",
      items: Object.entries(FEELING_LABELS).map(([key, label]) => ({
        value: key,
        label,
        color: colors.feeling[key],
      })),
      valueOf: (p) => p.feeling,
      colorOf: (p) => colors.feeling[p.feeling] ?? colors.context,
    };
  }
  if (colorBy === "day") {
    const days = meta.days ?? [];
    const indexOf = new Map(days.map((d, i) => [d, i]));
    const step = (p) => indexOf.get(p.day) ?? 0;
    const [first, last] = days.length
      ? windowDates(days, 0, days.length, meta.starts_at)
      : [null, null];
    return {
      ...places,
      id: "day",
      kind: "ramp",
      items: [],
      // The gradient's ends read as days ("Nov 18", "Dec 1").
      ramp: {
        from: colors.context,
        to: colors.ramp,
        first,
        last,
      },
      valueOf: step,
      colorOf: (p) =>
        mixColor(colors.context, colors.ramp, step(p) / (DAY_STEPS - 1)),
    };
  }
  if (typeof colorBy === "string" && colorBy.startsWith("attr:")) {
    const key = colorBy.slice(5);
    const story = storyKeys(meta).includes(key)
      ? meta.story_values?.[key] ?? storyValue(allPoints(groups), key)
      : null;
    return {
      ...places,
      id: colorBy,
      key,
      ...attrScale(groups, key, story, colors, theme),
    };
  }
  return group;
}

// Clicking a legend item shows only it; Shift-click adds or removes it;
// clicking the only one shown again shows them all.
export function isolate(current, value, add) {
  if (add && current) {
    const next = new Set(current);
    if (next.has(value)) next.delete(value);
    else next.add(value);
    return next.size ? next : null;
  }
  if (current && current.size === 1 && current.has(value)) return null;
  return new Set([value]);
}

/**
 * The legend's rows beyond the colour items: the regions of What the AI
 * did, Suggested, Other, Recent and Failing, each shown only when the map
 * has one.
 */
export function legendMarks({
  groups,
  lens,
  scale,
  showOther,
  theme,
  unit = "sessions",
  compare = false,
  allChange = null,
}) {
  const colors = mapColors(theme);
  const marks = [];
  if (scale.kind === "group" && lens === "did") {
    const regions = new Set(groups.map((g) => g.topic.region).filter(Boolean));
    Object.entries(REGION_LABELS).forEach(([key, label]) => {
      if (regions.has(key))
        marks.push({
          id: `region:${key}`,
          label,
          color: colors.region[key],
          tip: REGION_TIPS[key]?.(unit),
        });
    });
  }
  if (scale.kind === "group") {
    if (groups.some((g) => g.topic.kind === "emerging"))
      marks.push({
        id: "suggested",
        label: "Suggested",
        mark: "ring",
        color: colors.suggested,
        tip: "Suggested group: not a topic yet",
      });
    // A hidden topic stays on the map, in Other's grey.
    if (groups.some((g) => g.topic.flags?.hidden))
      marks.push({
        id: "hidden",
        label: "Hidden topics",
        color: colors.other,
        tip: "Topics hidden from Topics: still on the map, in grey",
      });
    const other = groups.find((g) => g.topic.kind === "other");
    if (other && showOther)
      marks.push({
        id: "other",
        label: "Other",
        color: colors.other,
        tip: Number.isFinite(other.topic.size)
          ? `Fits no group yet · ${other.topic.size.toLocaleString("en-US")} ${unit}`
          : "Fits no group yet",
      });
  }
  if (groups.some((g) => g.points.some((p) => p.placed)))
    marks.push({
      id: "recent",
      label: "Recent",
      mark: "hollow",
      color: colors.context,
      tip: "New since the nightly refresh: placed next to its group within about 15 minutes, exact spot after the nightly refresh",
    });
  if (
    scale.kind !== "ramp" &&
    scale.id !== "sentiment" &&
    groups.some((g) => g.topic.lobes?.length)
  )
    marks.push({
      id: "failing",
      label: "Failing",
      mark: "lobe",
      color: colors.failing,
      tip: "A part of a group that fails far more than the rest. Solid red ring; a red outline on the whole group when it is almost all of it",
    });
  // Compare with last week: last week's dots as faint rings, and what every
  // session together did meanwhile ("all sessions +65%"), beside the groups'
  // own changes.
  if (compare)
    marks.push({
      id: "before",
      label: allChange ? `Before · ${allChange}` : "Before",
      mark: "hollow",
      color: colors.context,
      tip: `Rings: where last week’s ${unit} sat`,
    });
  return marks;
}
