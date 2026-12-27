import { paths } from "src/routes/paths";
import {
  fiGetRequest,
  requestSnippets,
} from "src/sections/common/commands/requestSnippets";
import { shortDay } from "../exploreModel";
import { csvCell } from "../topicsCsv";
import { defaultMeasureId, isTested } from "../measures";

// The time range's presets, as the hub's other tabs offer them. Today and
// Yesterday are calendar days (UTC, as the daily counts are). Past 14D and
// Past 24h are what older links carry: still read and named, offered only
// where a longer range can't draw (14D on the map and the volume views).
export const PERIODS = [
  { id: "today", label: "Today" },
  { id: "yesterday", label: "Yesterday" },
  { id: "7", label: "Past 7D" },
  { id: "30", label: "Past 30D" },
  { id: "90", label: "Past 3M" },
  { id: "14", label: "Past 14D", legacy: true },
  { id: "1", label: "Past 24h", legacy: true },
];
export const DEFAULT_PERIOD = "7";
const DAY_MS = 86400000;
const CALENDAR_DAYS = new Set(["today", "yesterday"]);
// Ranges longer than the map and the volume views draw.
const LONG_PERIODS = new Set(["30", "90"]);
const SHORT_VIEW_PERIODS = new Set(["today", "yesterday", "7", "14"]);

/**
 * The presets a view offers and the one it shows for the `days` asked for.
 * A long range on a view that draws two weeks at most shows Past 14D; an
 * older link's preset stays shown while it is the one chosen; anything
 * else unknown shows Past 7D.
 */
export function periodChoices(days, shortView = false) {
  const asked = days || DEFAULT_PERIOD;
  const offered = (period) => {
    if (period.id === asked) return !shortView || !LONG_PERIODS.has(asked);
    if (shortView) return SHORT_VIEW_PERIODS.has(period.id);
    return !period.legacy;
  };
  const options = PERIODS.filter(offered);
  const want = shortView && LONG_PERIODS.has(asked) ? "14" : asked;
  const chosen =
    options.find((period) => period.id === want) ??
    options.find((period) => period.id === DEFAULT_PERIOD);
  // The longer range asked for, which this view shortened; the link keeps
  // it, so the other views show it again.
  const longer = PERIODS.find((period) => period.id === asked);
  const shortened = want !== asked && longer ? longer : null;
  return { options, chosen, shortened };
}

/**
 * What the time range says when its view shortened a longer range, so the
 * change is never silent: its tooltip and the line atop its menu. Null when
 * nothing was shortened.
 */
export function shortenedNote(shortened, chosen) {
  if (!shortened || !chosen) return null;
  return `This view shows ${chosen.label} at most. ${shortened.label} stays chosen for the other views.`;
}

/** The preset whose window is exactly `start` to `end`, else null. */
export function periodOfWindow(start, end) {
  const from = Date.parse(start);
  const to = Date.parse(end);
  if (!Number.isFinite(from) || !Number.isFinite(to)) return null;
  const match = PERIODS.find((period) => {
    const window = reportWindow(period.id, to);
    return Date.parse(window.start) === from && Date.parse(window.end) === to;
  });
  // A whole day is Today in its last hour, and Yesterday once it is over.
  if (match?.id === "today" && to - from === DAY_MS && Date.now() >= to)
    return "yesterday";
  return match?.id ?? null;
}

// The longest window the server reads, and the longest a short view draws.
const LONGEST_MS = 92 * DAY_MS;
const SHORT_VIEW_MS = 14 * DAY_MS;
/**
 * The period an address names by its own dates (`start` and `end`, no
 * `days`), as the time range shows it: `{id, label, disabled, days, window,
 * note}`. Its window is the last two weeks of them on a view that draws no
 * more, which `note` says. Null without two dates the server can read.
 */
export function addressedPeriod(params, shortView = false) {
  if (params.get("days")) return null;
  const from = Date.parse(params.get("start"));
  const to = Date.parse(params.get("end"));
  if (!(from < to) || to - from > LONGEST_MS) return null;
  const cut = shortView && to - from > SHORT_VIEW_MS;
  const begins = cut ? to - SHORT_VIEW_MS : from;
  const [asked, start, end] = [from, begins, to].map((at) =>
    new Date(at).toISOString(),
  );
  const labelOf = (first) => `${shortDay(first)} – ${shortDay(end)}`;
  return {
    id: "custom",
    label: labelOf(start),
    disabled: true,
    days: Math.max(1, Math.round((to - begins) / DAY_MS)),
    window: { start, end },
    note: cut
      ? `This view shows two weeks at most. ${labelOf(asked)} stays chosen for the other views.`
      : null,
  };
}

/** The days a preset spans, for a row's daily bars: a calendar day is 1. */
export const periodDays = (id) =>
  CALENDAR_DAYS.has(id) ? 1 : Number(id) || Number(DEFAULT_PERIOD);
export const BASELINES = [
  { id: "prev7", label: "Previous 7 days" },
  { id: "prev30", label: "Previous 30 days" },
  { id: "none", label: "None" },
];
// The Explore views: a tile's short name (`label`), the card's title (the
// View menu's name for it), its icon and what its picture is.
export const DIAGNOSTICS = [
  {
    id: "moved",
    label: "What moved",
    title: "What moved this week",
    icon: "solar:sort-vertical-linear",
    detail: "Step bars: each topic’s share of the change",
  },
  {
    id: "trends",
    label: "Trends",
    title: "New, growing or fading",
    icon: "solar:graph-up-linear",
    detail: "Small charts: 14 days of volume per topic",
  },
  {
    id: "hurt",
    label: "Hardest hit",
    title: "Who is hit hardest",
    icon: "solar:users-group-rounded-linear",
    detail: "Ranked gaps: one group against the rest of its topic",
  },
  {
    id: "evals",
    label: "Evals vs users",
    title: "Evals vs users",
    icon: "solar:clipboard-check-linear",
    detail: "Lines: your eval against what users got, day by day",
  },
  {
    id: "fixfirst",
    label: "Fix first",
    title: "What to fix first",
    icon: "solar:list-check-linear",
    detail: "Ranked bars: unresolved {many}, with the kind of fix",
  },
  {
    id: "silent",
    label: "Silent failures",
    title: "Struggles with no error",
    icon: "solar:eye-closed-linear",
    detail: "Back-to-back bars: errors against what users did",
  },
  {
    id: "spend",
    label: "Spend",
    title: "Where the money goes",
    icon: "solar:dollar-minimalistic-linear",
    detail: "Paired bars: share of {many} against share of spend",
  },
];
// The pictures of your topics in the View menu: an icon and what each shows.
const VIEW_LINES = {
  bars: ["solar:chart-2-linear", "Size and how each topic ended"],
  time: ["solar:graph-up-linear", "The measure per topic over 14 days"],
  matrix: ["solar:widget-4-linear", "{Many} per topic, day by day"],
  map: [
    "solar:layers-minimalistic-linear",
    "Similar conversations sit together",
  ],
  table: ["solar:list-check-linear", "Every number in rows"],
};
// The heatmap's name and line when it crosses the two groupings.
const CROSS_VIEW = [
  "Requests × failures",
  "solar:widget-4-linear",
  "What users want (rows) against where the AI fell short (columns)",
];
const inWords = (text, words) =>
  text
    .replace("{many}", words.many)
    .replace(
      "{Many}",
      words.many.charAt(0).toUpperCase() + words.many.slice(1),
    );

// What the page reads for itself and the public Topics read leaves out.
const PAGE_ONLY_PARAMS = new Set(["project_id", "with_why", "daily_measure"]);
const RELATIVE_PERIOD = /^\d{1,2}$/;

/**
 * The read behind the Topics list as a command to run elsewhere: the public
 * Topics read (GET /tracer/v1/projects/<project>/topics/), signed with an
 * API key pair, for the grouping, measure, compare and filters on screen.
 * A "Past N days" period goes as `range=Nd`, so the command reads the
 * latest list whenever it runs; a calendar day (Today, Yesterday) keeps its
 * start and end.
 */
export function overviewCall(params, host = "", period = null) {
  const range = RELATIVE_PERIOD.test(String(period ?? ""))
    ? `${period}d`
    : null;
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (PAGE_ONLY_PARAMS.has(key)) continue;
    if (range && (key === "start" || key === "end")) continue;
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) {
      if (value.length) query.set(key, JSON.stringify(value));
      continue;
    }
    query.set(key, String(value));
  }
  if (range) query.set("range", range);
  const project = encodeURIComponent(params.project_id ?? "");
  return [
    "curl",
    '-H "X-Api-Key: $FI_API_KEY"',
    '-H "X-Secret-Key: $FI_SECRET_KEY"',
    `"${String(host).replace(/\/$/, "")}/tracer/v1/projects/${project}/topics/?${query}"`,
  ].join(" ");
}

/**
 * The View menu: "See your topics" (each picture with its icon and what it
 * shows), then "Explore" (each view by its card's title). `options` are the
 * views the page offers; `voice` names Spend by call time; `cross` says
 * the Heatmap draws requests against failures on this grouping.
 */
export function viewMenu(
  options,
  words = { many: "sessions" },
  voice = false,
  cross = false,
) {
  const explore = new Map(DIAGNOSTICS.map((d) => [d.id, d]));
  const pictures = options.filter((o) => !explore.has(o.id));
  const views = options.filter((o) => explore.has(o.id));
  const line = (o) => {
    // With both groupings on, the heatmap is requests × failures.
    if (cross && o.id === "matrix")
      return {
        ...o,
        label: CROSS_VIEW[0],
        icon: CROSS_VIEW[1],
        detail: CROSS_VIEW[2],
      };
    const [icon, detail] = VIEW_LINES[o.id] ?? [];
    return { ...o, icon, detail: detail ? inWords(detail, words) : o.detail };
  };
  const card = (o) => {
    const d = explore.get(o.id);
    const spendByTime = voice && o.id === "spend";
    return {
      id: o.id,
      label: spendByTime ? "Where call time goes" : d.title,
      icon: d.icon,
      detail: spendByTime
        ? "Paired bars: share of calls against share of call time"
        : inWords(d.detail, words),
    };
  };
  return [
    { group: "See your topics" },
    ...pictures.map(line),
    ...(views.length ? [{ group: "Explore" }, ...views.map(card)] : []),
  ];
}

// What each built-in grouping holds, in the project's unit words.
const LENS_DETAIL = {
  want: (one) => `Groups every ${one} by what the user came to do`,
  short: (one, many) =>
    `Groups ${many} by the way the AI fell short; ${many} with no problem are left out`,
  feel: (one) => `Groups every ${one} by how the user felt at the end`,
};

/**
 * Group by's options: each grouping with what it holds and its topic count,
 * or "Sorting" while a new grouping is first sorted.
 */
export function lensOptions(lenses, config) {
  const label = config?.unit_label ?? {};
  const one = label.one ?? "session";
  const many = label.many ?? "sessions";
  const stored = config?.lenses ?? [];
  const sorting = new Set(
    stored.filter((l) => l?.sorting != null).map((l) => l.id),
  );
  const failed = new Set(stored.filter((l) => l?.failed).map((l) => l.id));
  const countOf = (l) => {
    if (sorting.has(l.id)) return "Sorting";
    if (failed.has(l.id)) return "Couldn't sort";
    // Its page draws the requests by feeling, not its own few topics: their
    // number would not be the number of rows.
    if (l.id === "feel") return null;
    return Number.isFinite(l.count)
      ? `${l.count} ${l.count === 1 ? "topic" : "topics"}`
      : null;
  };
  return lenses.map((l) => ({
    ...l,
    detail:
      LENS_DETAIL[l.id]?.(one, many) ??
      `Your grouping: by ${String(l.name ?? l.id).toLowerCase()}`,
    count: countOf(l),
  }));
}

export const DEFAULT_SORT = { id: "sessions", label: "Most sessions" };
export const LIVE_SORTS = [
  DEFAULT_SORT,
  { id: "unresolved", label: "Most unresolved" },
  { id: "change", label: "Largest change" },
  { id: "measure", label: "By measure" },
  { id: "name", label: "Name A–Z" },
];

/**
 * The sorts in the page's words: "Most sessions", "Most unresolved
 * sessions", "Lowest resolution rate" (highest where lower is better),
 * "Biggest drop vs last week" (rise where lower is better; off with no
 * compare) and "Name A–Z".
 */
export function liveSorts({ measure, compare, words, unresolved } = {}) {
  const many = words?.many ?? "sessions";
  const lower = measure?.higher_is_better === false;
  const name = (measure?.label ?? "measure").toLowerCase();
  const since = {
    prev7: "last week",
    prev30: "the 30 days before",
  }[compare?.id];
  const vs =
    since ?? compare?.label?.replace(/^Before /, "before ") ?? "the compare";
  return [
    { id: "sessions", label: `Most ${many}`, detail: "Longest bar first" },
    {
      id: "unresolved",
      label: `Most ${(unresolved ?? "Unresolved").toLowerCase()} ${many}`,
      detail: "Biggest red part of the bar first (a count, not a rate)",
    },
    {
      id: "measure",
      label: `${lower ? "Highest" : "Lowest"} ${name}`,
      detail: "The number in the right-hand column, worst first",
    },
    {
      id: "change",
      label: `${lower ? "Biggest rise" : "Biggest drop"} vs ${vs}`,
      detail:
        compare?.id === "none"
          ? "Pick a compare to sort by its change"
          : "Worst change first",
      disabled: compare?.id === "none",
    },
    { id: "name", label: "Name A–Z" },
  ];
}
// The page's reads ask for windows that end on the next whole hour, so every
// read of a scope within the hour, by anyone, is one the server keeps a copy
// of (it reads again when new sessions are sorted or the topics change). A
// manual refresh reads to the moment.
const HOUR_MS = 3600000;
// A window read in the last two minutes (the cache keeps a read that long)
// is read again when the page opens, so a return shows the cached topics at
// once instead of waiting for a window no cache holds.
const KEEP_WINDOW_MS = 120000;
const lastWindow = new Map();
export const currentWindow = () => Math.ceil(Date.now() / HOUR_MS) * HOUR_MS;
/** Where a project's page window ends when the page opens. */
export function openingWindow(projectId) {
  const kept = lastWindow.get(projectId);
  return Number.isFinite(kept) && Date.now() - kept < KEEP_WINDOW_MS
    ? kept
    : currentWindow();
}
/** Keeps where the project's page window ends, for `openingWindow`. */
export function rememberWindow(projectId, end) {
  lastWindow.set(projectId, end);
}

/**
 * The map read's parameters (E33): the page's window end, its period up to
 * the two weeks the map draws, its filters, and the full dot budget. The
 * map and the hub's early read build them here, so both ask the same.
 */
export function mapReadParams({ projectId, lens, end, days, filters }) {
  const period = Math.min(14, Number(days));
  return {
    project_id: projectId,
    lens,
    start: new Date(Date.parse(end) - period * DAY_MS).toISOString(),
    end,
    filters,
    max_points: 6000,
  };
}

export function reportWindow(days, end) {
  if (CALENDAR_DAYS.has(days)) {
    // Today runs from midnight to now (a minute at least); Yesterday is the
    // whole day before. `end` is the next whole hour: in the day's last hour
    // that is the next midnight, which closes today and starts no new day.
    const midnight = Math.floor((end - 1) / DAY_MS) * DAY_MS;
    const from = days === "today" ? midnight : midnight - DAY_MS;
    const to = days === "today" ? Math.max(end, midnight + 60000) : midnight;
    return {
      start: new Date(from).toISOString(),
      end: new Date(to).toISOString(),
    };
  }
  const span = Number(PERIODS.find((p) => p.id === days)?.id ?? DEFAULT_PERIOD);
  return {
    start: new Date(end - span * DAY_MS).toISOString(),
    end: new Date(end).toISOString(),
  };
}
// What each grouping on the map holds, in the project's unit words (Group
// by's lines in the hub).
const MAP_DETAIL = {
  want: (one) => `Groups every ${one} by what the user came to do`,
  short: (one, many) =>
    `Groups ${many} by the way the AI fell short; ${many} with no problem are left out`,
  feel: (one, many) =>
    `Groups ${many} by the feeling the user showed; ${many} with none are left out`,
};

/**
 * Group by on the map: the groupings with what each holds, and the
 * map-only "What the AI did" (the agent's own steps) when the map has it.
 */
export function mapGroupings(lenses, config) {
  const label = config.unit_label ?? {};
  const one = label.one ?? "session";
  const many = label.many ?? "sessions";
  const out = lenses.map((l) => ({
    ...l,
    detail: MAP_DETAIL[l.id]?.(one, many),
  }));
  if (config.lenses?.some((l) => l.map_only))
    out.push({
      id: "did",
      label: "What the AI did",
      name: "What the AI did",
      count: "Map only",
      detail: "The agent’s own steps, grouped by behaviour",
    });
  return out;
}

export function liveLenses(config) {
  return (config.lenses ?? [])
    .filter((l) => l?.id && l.enabled !== false && !l.map_only)
    .map((l) => ({
      ...l,
      label: l.name || l.id,
      name: l.name || l.id,
      count: config.topics_per_lens?.[l.id] ?? null,
    }));
}
// Basic reads have evidence of execution failures and telemetry. They
// cannot report resolution, user sentiment, or conversational signals.
export const supportedInBasic = (id) =>
  [
    "error_share",
    "cost_per_session",
    "latency_p50",
    "latency_p95",
    "thumbs_down_rate",
  ].includes(id) ||
  id?.startsWith("attr:") ||
  id?.startsWith("eval:");
// A feeling's share of each request: on How users feel the rows are the
// feelings themselves, so each would read 0% or 100%.
const FEELING_SHARES = new Set([
  "frustrated_share",
  "satisfied_share",
  "confused_share",
]);

// Where AI falls short's own measure: the design lists it only there, under
// "This grouping".
const SHORT_OWN = "ended_badly";

/** The measure catalog a grouping offers: How users feel drops the shares
 * of a feeling, which only read across requests, and every grouping but
 * Where AI falls short drops Ended badly, its own measure. */
export function lensCatalog(catalog, lensId) {
  if (!catalog?.groups) return catalog;
  const dropped = (item) =>
    (lensId === "feel" && FEELING_SHARES.has(item.id)) ||
    (lensId !== "short" && item.id === SHORT_OWN);
  return {
    ...catalog,
    groups: catalog.groups
      .map((group) => ({
        ...group,
        items: (group.items ?? []).filter((item) => !dropped(item)),
      }))
      .filter((group) => group.items.length > 0),
  };
}

export function measureChoices(catalog, fallback, basic = false) {
  const options = (catalog?.groups ?? []).flatMap((group) => group.items ?? []);
  if (fallback?.id && !options.some((option) => option.id === fallback.id))
    return [fallback, ...options];
  return basic ? options.filter(({ id }) => supportedInBasic(id)) : options;
}

/**
 * The Measure menu: the catalog's groups as headings ("This grouping",
 * "Detected from behaviour", "Evals", "Attributes"), each measure with what
 * it reads. Basic sorting keeps only what it can read.
 */
export function measureMenu(catalog, basic = false) {
  const out = [];
  for (const group of catalog?.groups ?? []) {
    const items = (group.items ?? []).filter(
      (item) => !basic || supportedInBasic(item.id),
    );
    if (!items.length) continue;
    if (group.label) out.push({ group: group.label });
    out.push(...items.map((item) => ({ ...item, detail: item.hint || null })));
  }
  return out;
}
export function scopeParams({
  projectId,
  lens,
  range,
  measure,
  filters,
  compare,
}) {
  return {
    project_id: projectId,
    lens,
    measure: measure || defaultMeasureId(lens),
    ...range,
    filters,
    compare,
  };
}
export function liveTopicPath(scope, topic, action, example, more = {}) {
  const query = new URLSearchParams({
    source: "live",
    measure: scope.measure,
    start: scope.start,
    end: scope.end,
    compare: scope.compare,
  });
  if (scope.basic) query.set("basic", "1");
  if (scope.cohort) query.set("cohort", scope.cohort);
  if (action) query.set("action", action);
  if (example) query.set("example", example);
  // A report's own question ("Why is Refund status worse on v2.4?").
  if (more.question) query.set("question", more.question);
  if (Number.isFinite(topic.goal)) query.set("goal", String(topic.goal));
  return `${paths.dashboard.insightsHub.topic(scope.project_id, topic.lens || scope.lens, topic.topic_id || topic.id)}?${query}`;
}

/**
 * A live topic's page with no window of its own: it opens on the Topics
 * list's default period. `source=live` keeps it the live page even where
 * the project also has a report.
 */
export function liveTopicHref(projectId, lens, topicId) {
  return `${paths.dashboard.insightsHub.topic(projectId, lens, topicId)}?source=live`;
}

// Whether the way into why a topic moved opens the explanation saved for
// this window. Only an unfiltered page opens it: with any filter on (a date
// filter included), a new one is started for the filtered sessions. The
// page's click and the lead card's words both read this.
export function opensSavedWhy(topic, filtered) {
  return Boolean(topic?.why?.explanation_id) && !filtered;
}

// Whether, with filters on, the way into why a topic moved opens the
// explanation saved for every session, as the design's "Why (unfiltered)"
// does, saying the filters are not applied there.
export function opensUnfilteredWhy(topic, filtered) {
  return Boolean(topic?.why?.explanation_id) && Boolean(filtered);
}

const FILTER_REFUSALS = new Set(["filters_unreadable", "filters_unavailable"]);

// Why the server refused the page's filters, in its own words ("These
// filters took too long to read. Narrow them and try again."), for the
// error state under "Could not read live topics"; null for any other
// failure, which keeps the plain title.
export function filterRefusal(error) {
  if (!FILTER_REFUSALS.has(error?.code)) return null;
  const said = [error.detail, error.message].find(
    (text) => typeof text === "string" && text.trim(),
  );
  return said ? said.trim() : null;
}

// Whether the same read may be answered when it is made again: not one whose
// filters the server refused (`filterRefusal`) until they change, unless it
// says to try again (they ran out of time).
export function mayRetry(refusal) {
  return !refusal || /\btry again\b/i.test(refusal);
}

// Join by server identifiers, never by rank. A filtered table can be
// reordered independently of its highlights, breakdown and daily series.
export function liveRows(
  overview,
  changes,
  split,
  basic = false,
  days = 14,
  period = null,
) {
  const cards = new Map((changes?.cards ?? []).map((c) => [c.topic_id, c]));
  const splitRows = new Map((split?.rows ?? []).map((r) => [r.topic_id, r]));
  const units = overview?.unit_label?.many ? overview.unit_label : null;
  // The outcome buckets in the project's words ("Completed", "Returned"),
  // for the outcome bars drawn from these rows.
  const outcomeLabels = overview?.outcome_labels ?? null;
  const filtered = Boolean(overview?.filters_note);
  return (overview?.topics ?? []).map((topic) => {
    const card = cards.get(topic.id);
    const series = card?.series ?? [];
    // A card's 14 days are the selected measure a day, except on a card that
    // counts (a new topic, a change in volume, a count on falls short): those
    // are units a day, and carry the measure only when the server sends it.
    const counts = card?.value?.unit === "count";
    const daily = !card
      ? []
      : counts
        ? series
            .filter((p) => p.measure !== undefined)
            .map((p) => ({
              date: p.date,
              value: p.measure,
              sessions: p.sessions,
            }))
        : series;
    // A drop, and the hero of any kind, say what fixing the topic means: its
    // title, its goal and its release on the measure. The other cards'
    // numbers are not the measure the goal is set on, so their topic's name
    // leads them.
    const hero = Boolean(card) && changes?.hero_id === card.id;
    const aligned =
      Boolean(card) &&
      card.value?.unit === overview.measure.unit &&
      (["regression", "mix_changed"].includes(card.kind) || hero);
    const day = card?.marker?.at?.slice(0, 10);
    // A story that counts (falls short's "2× as often", or a peak the
    // server made the hero, framed in units a day): its number is units a
    // day against a count goal, not the measure.
    const countStory = hero && counts;
    return {
      ...topic,
      // Read from the server's live tables, not from a saved report.
      live: true,
      // The server picked this card as the one worth fixing first.
      hero,
      // The card's own number (a peak's share of one ask against all) and
      // its title ("Billing question: worst on Concierge 3.1").
      cardValue: card?.value ?? null,
      cardTitle: card?.title ?? null,
      countValue: countStory ? card.value : null,
      countGoal: countStory && Number.isFinite(card.goal) ? card.goal : null,
      basic,
      outcomes: basic ? null : topic.outcomes,
      chips: topic.chips ?? [],
      // What the server's change card says about this topic, if it has one:
      // the kind of change, its one chip, its action and its explanation.
      kind: card?.kind ?? null,
      chip: card?.chip ?? null,
      action: card?.action ?? null,
      tooltip: card?.tooltip || null,
      filteredNote: card?.filtered_note || null,
      // The filters keep only the release's units: the card has no before,
      // so no change is drawn beside its number (overview.js dChip).
      noBefore:
        Boolean(card?.filtered_note) &&
        card?.value != null &&
        Object.hasOwn(card.value, "before") &&
        card.value.before === null,
      sparkline: (topic.sparkline ?? []).slice(-days),
      // The period's length, for words such as "this week".
      periodDays: days,
      // The period's name ("Past 30D"), beside a number whose chart spans
      // other days.
      periodLabel: period,
      // The server's 14 days whatever the period, so a card's chart spans the
      // same days with a change card or without one.
      trend: topic.sparkline ?? [],
      // What this project counts ("runs", "calls"), its words for the
      // outcomes, and whether filters narrow the scope.
      units,
      outcomeLabels,
      filtered,
      daily,
      marker:
        day && (aligned || countStory)
          ? { date: day, label: card.marker.name, release: true }
          : null,
      goal: aligned ? card.goal ?? null : null,
      // Why the goal is where it is, for its tooltip.
      // A count hero's goal has its own reason ("the level of the week
      // before: 657 a day").
      goalWhy: aligned || countStory ? card.goal_why || null : null,
      why: topic.why ?? card?.why ?? null,
      headline: (aligned || countStory) && card.title ? card.title : topic.name,
      comparison: overview.compare?.label ?? null,
      facts: { cost: { per_session: topic.cost?.per_session_usd } },
      cells: splitCells(split, splitRows.get(topic.id)),
    };
  });
}

// A split row's cells in the order of the split's values, null where it has
// none of a value.
function splitCells(split, row) {
  const cells = new Map((row?.cells ?? []).map((c) => [c.v, c]));
  return (split?.values ?? []).map(({ v }) => {
    const cell = cells.get(v);
    return cell
      ? {
          n: cell.sessions,
          value: cell.too_few ? null : cell.value,
          tooFew: cell.too_few,
        }
      : null;
  });
}

/**
 * The sessions in none of the listed topics, as a row beside them, so the
 * rows add up to every session: the read's `other` with a topic row's fields,
 * empty where nothing is known. It is no topic: it opens nothing, is never
 * ranked and never called out. Null when there are none, as on a grouping
 * whose own topic named Other counts them. `split` gives its reading of each
 * value; Basic reading (`basic`) has no outcomes.
 */
export function otherRow(source, { split = null, basic = false } = {}) {
  const other = source?.other;
  if (!(other?.sessions > 0)) return null;
  return {
    ...other,
    id: "other",
    is_other: true,
    live: true,
    name: other.label || "Other",
    outcomes: basic ? null : other.outcomes ?? null,
    feelings: other.feelings ?? null,
    measure: other.measure ?? { value: null, previous: null, delta: null },
    cost: other.cost ?? null,
    units: source.unit_label?.many ? source.unit_label : null,
    chips: [],
    cells: splitCells(split, split?.other),
    sparkline: [],
    daily: [],
  };
}

/**
 * On How users feel, the sessions in no topic because the user showed no
 * feeling, as a row of their own after Other. Null on any other grouping, and
 * when there are none.
 */
export function noFeelingRow(source, lensId) {
  const none = lensId === "feel" ? source?.no_feeling : null;
  if (!(none?.sessions > 0)) return null;
  const units = source.unit_label?.many || "sessions";
  return {
    id: "no-feeling",
    name: "Showed no feeling",
    sessions: none.sessions,
    share: none.share,
    tip: `In these ${units} nothing the user wrote showed a feeling, so there is nothing to sort`,
    outcomes: null,
    measure: { value: null, previous: null, delta: null },
    cells: [],
  };
}

/** What the Other row holds, for its tooltip. */
export function otherTip(lensId, units = "sessions") {
  if (lensId === "short")
    return `In these ${units} the AI fell short in a way none of the topics is`;
  if (lensId === "feel")
    return `In these ${units} the user showed a feeling that fits none of the topics`;
  return `These ${units} are in none of the topics: not like enough to any of them, or in a hidden one`;
}

/**
 * The cards the server ranked, each with what Simulate found when it tried
 * its topic's fix (`simulation`: the newest run with a winning change), from
 * GET /tracer/topics/simulations/. A run on another topic's cases (`through`)
 * tried a few of the topic's at most: a card says nothing of it, the topic's
 * page does. A null or undefined ranking (loading, off) stays as it is.
 */
export function withSimulations(ranked, results) {
  if (!Array.isArray(ranked) || !results?.length) return ranked;
  const byTopic = new Map(
    results
      .filter((result) => !result.through)
      .map((result) => [result.topic_id, result]),
  );
  return ranked.map((topic) =>
    byTopic.has(topic.id)
      ? { ...topic, simulation: byTopic.get(topic.id) }
      : topic,
  );
}

export function rankedHighlights(rows, payload, measureId) {
  // A silent/basic read has no resolution outcome. Rank by measured errors
  // affecting users, even when every subject is new on the first pass.
  if (measureId === "error_share" && rows[0]?.basic) {
    const count = (t) => Math.round((t.measure?.value ?? 0) * t.sessions);
    return [...rows]
      .filter((t) => t.sessions > 0)
      .sort((a, b) => count(b) - count(a) || b.sessions - a.sessions)
      .slice(0, 3);
  }
  // The server's cards are still loading. Returning no lead keeps the page
  // from showing a guessed lead that swaps when the cards arrive. With no
  // read (null: off, or failed) there is no server ranking (undefined), so
  // the topics themselves are ranked; a read with no cards ranks none.
  if (payload === undefined) return null;
  if (payload === null) return undefined;
  const cards = [...(payload?.cards ?? [])].sort(
    (a, b) =>
      Number(b.id === payload.hero_id) - Number(a.id === payload.hero_id),
  );
  const byId = new Map(rows.map((t) => [t.id, t]));
  const shown = [];
  for (const card of cards) {
    const topic = byId.get(card.topic_id);
    if (topic && topic.sessions > 0) shown.push(topic);
    byId.delete(card.topic_id);
    if (shown.length === 3) break;
  }
  return shown;
}

// 5 points or more on a rate, or a tenth or more of the value before on any
// other measure.
function bigChange(reading, unit) {
  const delta = reading?.delta;
  if (!Number.isFinite(delta) || Math.abs(delta) < 1e-8) return false;
  if (unit === "pct") return Math.abs(delta) >= 0.05 - 1e-9;
  const previous = reading?.previous;
  if (!Number.isFinite(previous)) return false;
  return Math.abs(delta) >= 0.1 * Math.abs(previous || 1) - 1e-12;
}

// A big change that was tested, as only a rate's is: it takes a colour. One
// the server can't tell from the usual ups and downs (`significant` false:
// too few sessions, or too small a move for as many) is never one, however
// big.
export const strongChange = (reading, unit) =>
  isTested(reading, unit) &&
  reading?.significant !== false &&
  bigChange(reading, unit);

// A change drawn as a chip: a strong one, or, in grey, one as big that
// nothing tested (money, time, a score).
export const shownChange = (reading, unit) =>
  strongChange(reading, unit) ||
  (!isTested(reading, unit) && bigChange(reading, unit));

// A topic that got worse by a change big enough to show. Only these rows keep
// full-strength colours; every other row is drawn calm.
export function worsened(reading, measure) {
  if (measure?.higher_is_better == null) return false;
  if (!strongChange(reading, measure.unit)) return false;
  return measure.higher_is_better ? reading.delta < 0 : reading.delta > 0;
}

// Every chip the server sends, on a topic row or on a change card.
export const CHIP_LABELS = {
  sorting: "Sorting",
  unsorted: "Couldn't sort",
  new: "New",
  got_worse: "Got worse",
  no_tool: "No tool",
  silent_failure: "No errors",
  no_errors: "No errors",
  expected_handoff: "Handoff expected",
  costs_most: "Costs the most",
  concentrated: "Concentrated",
  grew: "Grew",
  fewer: "Fewer",
  worth_a_look: "Worth a look",
  // Not "From Insights": every topic is in Insights, the hub's own name.
  from_reports: "From a report",
  from_review: "From review",
  from_ask: "From Ask",
  // What to fix first's kinds of fix.
  always_low: "Below average",
  high_volume: "High volume",
  // A step or row where handing over to a person is by design.
  expected_here: "Expected here",
  // Where the money goes.
  overspend: "Overspend",
  cheaper: "Could run cheaper",
  most_escalated: "Most escalated",
};
export const CHIP_TIPS = {
  sorting: "Still sorting past sessions into this topic",
  unsorted:
    "Topics couldn't match this topic to your sessions here, so it holds none: its words alone can't be compared with them. Add it again from example sessions, or remove it.",
  new: "First seen this period",
  got_worse: "Its measure got worse than in the period before",
  no_tool: "Users ask for it, but the agent has no tool that can do it",
  silent_failure: "Users struggle here and no error is logged",
  no_errors: "Users struggle here and no error is logged",
  expected_handoff: "Handing these to a person is expected",
  costs_most: "The biggest spend of any topic this period",
  concentrated: "Most of the problem sits in one group, such as one version",
  grew: "More than in the period before, by 30% or more compared with the other sessions",
  fewer:
    "Fewer than in the period before, by 30% or more compared with the other sessions",
  always_low: "Worse than the project average in this period",
  high_volume: "Served about as well as average; it is here because it is big",
  expected_here: "Handing over to a person is expected here",
  overspend: "Its share of spend is 1.5 times its share of sessions or more",
  cheaper: "A cheaper model resolves this topic as well",
  most_escalated: "Handed to a person more often than any other topic",
};

// The tips that name the units, in the project's word for them.
const UNIT_TIPS = {
  sorting: (many) => `Still sorting past ${many} into this topic`,
  unsorted: (many) =>
    `Topics couldn't match this topic to your ${many} here, so it holds none: its words alone can't be compared with them. Add it again from example ${many}, or remove it.`,
  grew: (many) =>
    `More than in the period before, by 30% or more compared with the other ${many}`,
  fewer: (many) =>
    `Fewer than in the period before, by 30% or more compared with the other ${many}`,
};

/** A chip's tip, naming the project's units (`many`: "runs", "calls"). */
export function chipTip(id, many = "sessions") {
  if (UNIT_TIPS[id]) return UNIT_TIPS[id](many);
  return CHIP_TIPS[id] ?? null;
}

// The chips an item shows: known ones, at most two, leaving out any in
// `hidden` (one that repeats what the item already shows).
export function shownChips(chips, hidden = []) {
  return [...new Set(chips ?? [])]
    .filter((id) => CHIP_LABELS[id] && !hidden.includes(id))
    .slice(0, 2);
}

const COMPACT = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumFractionDigits: 1,
});
// "47.9k", "184k", "1.2M": a count short enough for a table column.
export const compactCount = (value) =>
  Number.isFinite(value) ? COMPACT.format(value).replace(/K$/, "k") : "–";

const utcToday = () => new Date().toISOString().slice(0, 10);

/**
 * A topic's daily series without today (UTC) while today holds nothing
 * yet: the day is still filling up, so a chart never ends on an empty
 * day. Once today has any, it stays.
 */
export function settledDays(series, today = utcToday()) {
  const days = series ?? [];
  const last = days.at(-1);
  const empty = last && String(last.date ?? "").slice(0, 10) === today;
  return empty && !(last.sessions > 0) ? days.slice(0, -1) : days;
}

/**
 * How many of a day's `sessions` its measure was read from (the point's
 * `readings`): an eval may have scored two of forty. All of them when the
 * point does not say.
 */
export const readingsOf = (point, sessions) =>
  Number.isFinite(point?.readings) ? point.readings : sessions;

/**
 * A daily count series without today (UTC): today is still filling up, so
 * a chart of units a day never ends on a part day that reads as a drop.
 * Points are `{date, value}` with an ISO date first.
 */
export function wholeDays(series, today = utcToday()) {
  const days = series ?? [];
  return String(days.at(-1)?.date ?? "").slice(0, 10) === today
    ? days.slice(0, -1)
    : days;
}

// The last whole day a new topic was seen on, and the days since it first
// appeared, for its card's "N sessions on <day>" and daily bars. Today (UTC)
// is still filling up, so it is left out, unless the topic was first seen
// today: then `partial` says the count is so far today.
export function newTopicDays(sparkline, today = utcToday()) {
  const all = (sparkline ?? []).slice(-14);
  // Today counts once it has any (the card's chart runs to today); with
  // none yet it is still filling up and is left out.
  const points =
    all.at(-1)?.date === today && !(all.at(-1).value > 0)
      ? all.slice(0, -1)
      : all;
  const first = points.findIndex((p) => p.value > 0);
  // The latest day with any, so a filter that keeps only today's never
  // reads "0 sessions on" the day before; none at all leaves the card its
  // period's total.
  const lastSeen = points.findLastIndex((p) => p.value > 0);
  const last = lastSeen < 0 ? null : points[lastSeen];
  return {
    last,
    days: first < 0 ? [] : points.slice(first, lastSeen + 1),
    partial: last?.date === today,
  };
}

// The order a split's columns read in: versions oldest to newest ("v2.3"
// before "v2.4"), every other value as the server sent it, after them. The
// result is the columns' indexes.
const VERSION = /^v?\d+(\.\d+)*([-+][\w.]+)?$/i;
export function splitOrder(labels) {
  const indexes = (labels ?? []).map((_, i) => i);
  const versions = indexes.filter((i) => VERSION.test(String(labels[i])));
  if (versions.length < 2) return indexes;
  versions.sort((a, b) =>
    String(labels[a]).localeCompare(String(labels[b]), "en", {
      numeric: true,
      sensitivity: "base",
    }),
  );
  return [...versions, ...indexes.filter((i) => !versions.includes(i))];
}

// How one group of a split compares with its topic overall: better, same or
// worse, and how strongly (0 to 1, full at 10 points on a rate or a fifth of
// the value on any other measure). Null when there is nothing to compare or
// no better direction.
export function splitTone(value, all, measure) {
  if (!Number.isFinite(value) || !Number.isFinite(all)) return null;
  if (measure?.higher_is_better == null) return null;
  const gap = value - all;
  const rate = measure.unit === "pct";
  const size = rate
    ? Math.abs(gap) / 0.1
    : Math.abs(gap) / (0.2 * Math.abs(all || 1));
  if (rate ? Math.abs(gap) < 0.01 - 1e-9 : size < 0.1)
    return { tone: "same", level: 0 };
  const better = measure.higher_is_better ? gap > 0 : gap < 0;
  return { tone: better ? "better" : "worse", level: Math.min(1, size) };
}

const xy = ([x, y]) => `${Number(x.toFixed(2))},${Number(y.toFixed(2))}`;

// An SVG path through `points` ([x, y] pairs) from index `from` to `to`, as
// a smooth line that never overshoots a reading (a monotone cubic). The
// slopes come from every point, so two stretches of one line meet smoothly.
export function smoothPath(points, from = 0, to = points.length - 1) {
  if (!points.length || to < from) return "";
  const n = points.length;
  const slope = [];
  for (let i = 0; i < n - 1; i += 1) {
    const dx = points[i + 1][0] - points[i][0];
    slope.push(dx ? (points[i + 1][1] - points[i][1]) / dx : 0);
  }
  const tangent = points.map((_, i) => {
    if (i === 0) return slope[0] ?? 0;
    if (i === n - 1) return slope[n - 2];
    return slope[i - 1] * slope[i] <= 0 ? 0 : (slope[i - 1] + slope[i]) / 2;
  });
  for (let i = 0; i < n - 1; i += 1) {
    if (!slope[i]) {
      tangent[i] = 0;
      tangent[i + 1] = 0;
    } else {
      const a = tangent[i] / slope[i];
      const b = tangent[i + 1] / slope[i];
      const length = a * a + b * b;
      if (length > 9) {
        const scale = 3 / Math.sqrt(length);
        tangent[i] = scale * a * slope[i];
        tangent[i + 1] = scale * b * slope[i];
      }
    }
  }
  let path = `M${xy(points[from])}`;
  for (let i = from; i < to; i += 1) {
    const [x0, y0] = points[i];
    const [x1, y1] = points[i + 1];
    const third = (x1 - x0) / 3;
    const start = [x0 + third, y0 + tangent[i] * third];
    const end = [x1 - third, y1 - tangent[i + 1] * third];
    path += ` C${xy(start)} ${xy(end)} ${xy(points[i + 1])}`;
  }
  return path;
}

// Error Feed's own time ranges, in days ("" is all time).
const ERROR_FEED_RANGES = [1, 7, 14, 30, 90];

/**
 * The Error Feed range a page's period of `days` opens on: the shortest of
 * Error Feed's own that holds it ("7" for Past 7D), else all time.
 */
export function errorFeedRange(days) {
  const range = ERROR_FEED_RANGES.find((n) => days <= n);
  return range ? String(range) : "";
}

// The text "Copy feature request" puts on the clipboard (overview.js:1290,
// SPEC.md:62): how many sessions (or the project's own unit, "runs") asked
// for the topic, how many of them went unresolved, and that the agent has
// no tool for it. The topic's name and numbers only, never a session's
// words. `days` names the period: 7 is "this week".
export function featureRequest(topic, { days } = {}) {
  const many = topic.units?.many || "sessions";
  // A row of the list carries its period's length (periodDays).
  const period =
    (days ?? topic.periodDays) === 7 ? "this week" : "in this period";
  const asked = Number.isFinite(topic.sessions)
    ? `${topic.sessions.toLocaleString("en-US")} ${many}`
    : `Some ${many}`;
  // A Fix first row carries its unresolved count rather than outcomes.
  const unresolved = topic.outcomes?.unresolved ?? topic.unresolved;
  const share =
    Number.isFinite(unresolved) && topic.sessions > 0
      ? Math.round((100 * unresolved) / topic.sessions)
      : null;
  const outcome =
    share == null ? "." : ` and the AI could not do it (${share}% unresolved).`;
  return `${asked} asked for “${topic.name}” ${period}${outcome} The agent has no tool for it.`;
}
/**
 * ⋯ › Copy API call: the curl that reads this list as JSON, the overview
 * the page reads, with the project, grouping, measure, window and compare
 * it shows (and its filters, when any), and the API key headers every
 * printed command uses.
 */
export function topicsApiCall(scope) {
  const params = {
    project_id: scope.project_id,
    lens: scope.lens,
    measure: scope.measure,
    start: scope.start,
    end: scope.end,
    compare: scope.compare,
    ...(scope.filters?.length
      ? { filters: JSON.stringify(scope.filters) }
      : {}),
  };
  return requestSnippets(fiGetRequest("/tracer/topics/overview/", params)).curl;
}

// The Heatmap crosses requests with failures, so it needs both groupings
// on, over a window the cross read takes (93 days at most). Otherwise the
// page keeps the older heatmap of topics by day.
const CROSS_MAX_DAYS = 93;
export function crossesLenses(lenses, scope) {
  const both = ["want", "short"].every((id) =>
    lenses.some((item) => item.id === id),
  );
  const span = Date.parse(scope.end) - Date.parse(scope.start);
  return both && span <= CROSS_MAX_DAYS * 86400000;
}

const CSV_OUTCOMES = [
  ["resolved", "Resolved"],
  ["partial", "Partly resolved"],
  ["escalated", "Escalated"],
  ["unresolved", "Unresolved"],
];

/** The list as a CSV: its rows, then Other and those who showed no feeling
 * where the page shows them. */
export function liveCsv(model, topics, other = null, noFeeling = null) {
  const rows = [...topics, other, noFeeling].filter(Boolean);
  const { measure, splits = [] } = model;
  const suffix = { pct: " %", usd: " USD", ms: " ms" }[measure.unit] ?? "";
  // Rates in whole percents, as the page shows them (61, not 60.99).
  const value = (v) =>
    Number.isFinite(v)
      ? measure.unit === "pct"
        ? Math.round(v * 100)
        : v
      : null;
  const many = model.unit_label?.many ?? "sessions";
  // The four outcome counts, in the project's words, as the design's file
  // has them (none in Basic reading, which has no outcomes).
  const outcomes = model.basic ? [] : CSV_OUTCOMES;
  const words = model.outcome_labels ?? {};
  const columns = [
    "Topic",
    many.charAt(0).toUpperCase() + many.slice(1),
    "Share %",
    measure.label + suffix,
    "Previous" + suffix,
    "Change" + (measure.unit === "pct" ? " pp" : suffix),
    ...splits.map((s) => s + suffix),
    ...outcomes.map(([id, word]) => words[id] || word),
  ];
  // The header comes first, as the design's file starts, so a spreadsheet
  // reads every line after it as a topic; the file's name says what it is.
  return [
    columns,
    ...rows.map((t) => [
      t.name,
      t.sessions,
      Number.isFinite(t.share) ? Math.round(t.share * 100) : null,
      value(t.measure.value),
      value(t.measure.previous),
      value(t.measure.delta),
      ...t.cells.map((c) => value(c?.value)),
      ...outcomes.map(([id]) => (t.outcomes ? t.outcomes[id] ?? 0 : null)),
    ]),
  ]
    .map((row) => row.map(csvCell).join(","))
    .join("\n");
}
