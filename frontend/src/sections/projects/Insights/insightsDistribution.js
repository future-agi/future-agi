import { dsPalette } from "src/theme/ds-tokens";
import {
  EXTENDED_CATEGORY_COLORS,
  HUB_CATEGORY_COLORS,
} from "src/sections/projects/LLMTracing/InstantEval/results/answerColors";

// Category identities keep their slot across sorting, filters and run paging.
// The eight slots are Instant eval's extended category hues: its four (blue,
// teal, pink and lime from the data set, each mode with its own step), then a
// lighter step of each. Never a status hue: red would read as the
// high-severity mark beside it. Each of the eight named series has a hue of
// its own; a category past the eighth slot takes the neutral mark. Only the
// identity overflow and unmatched items fold into labelled Other; the trend
// names its own eight (see trendIdentities). With `foldBySize` (the Insights
// hub) a bar names its largest categories instead, folds the smaller ones
// into "N more", and keeps Other for unmatched items alone; `foldRest` does
// the same for the trend. A category the hub bar names can sit past the
// eighth slot (a report saved with more than eight), so the hub has twelve
// slots (HUB_CATEGORY_PALETTE): the same eight, then a darker step of the
// four. Grey is left to "N more" and Other.
export const CATEGORY_PALETTE = EXTENDED_CATEGORY_COLORS;
export const HUB_CATEGORY_PALETTE = HUB_CATEGORY_COLORS;
export const OTHER_COLOR = {
  light: dsPalette("light").text.disabled,
  dark: dsPalette("dark").text.disabled,
};
export const OTHER_ID = "__other__";
// The categories a size-folded bar does not name, drawn as one "N more"; in
// the trend, the ones it does not name with `foldRest`.
export const REST_ID = "__rest__";
const IDENTITY_SLOT_LIMIT = 8;
const hasIdentitySlot = (id, order) => {
  const slot = order.indexOf(id);
  return slot >= 0 && slot < IDENTITY_SLOT_LIMIT;
};

export const categoryRowId = (id) => `insights-category-${id}`;

export const isMutedCategory = (category) =>
  category?.status === "unmatched" ||
  /^other$/i.test(String(category?.name || "").trim());

const byCountDesc = (a, b) => (b.count || 0) - (a.count || 0);
const text = (value) => String(value || "");
const byCountThenName = (a, b) =>
  byCountDesc(a, b) ||
  text(a.name).localeCompare(text(b.name)) ||
  text(a.id).localeCompare(text(b.id));
// A run with results to show: completed, with categories.
const hasResults = (run) =>
  run?.status === "completed" && Boolean(run.distribution?.length);

// Top-level items of a run in the shape the charts use.
export const runTops = (run) =>
  (run?.distribution || []).map((d) => ({
    id: d.category_id,
    name: d.name,
    count: d.count || 0,
    share: d.share || 0,
    status: d.status,
  }));

export const resultTops = (categories = []) =>
  categories
    .filter((c) => c.level === 1)
    .map((c) => ({
      id: c.id,
      name: c.name,
      count: c.stats?.count || 0,
      share: c.stats?.share || 0,
      status: c.status,
    }));

/**
 * Slot order for category ids. The report's saved categories (`taxonomy`
 * tops, the same on the reports home and the report page) come first, then
 * `lead` as given, then categories first seen in `runs` (oldest run first),
 * then `extra` (the current run's tops, which may not be in the run list yet).
 */
export function buildColorOrder({
  taxonomy,
  lead = [],
  runs = [],
  extra = [],
} = {}) {
  const order = [];
  const seen = new Set();
  const add = (item) => {
    if (!item?.id || seen.has(item.id) || isMutedCategory(item)) return;
    seen.add(item.id);
    order.push(item.id);
  };
  (taxonomy?.tops || []).forEach(add);
  lead.forEach(add);
  [...runs]
    .sort((a, b) => new Date(a.created_at) - new Date(b.created_at))
    .forEach((run) => [...runTops(run)].sort(byCountDesc).forEach(add));
  [...extra].sort(byCountDesc).forEach(add);
  return order;
}

/**
 * The slot order of one report, shared by its card on the rail and its
 * page. `config` is a list item (latest run only) or the full report (with
 * `runs`, newest first); `extra` is the open run's tops. With saved
 * categories the order is theirs, as before; categories that are not saved
 * then follow the runs each side can see, so they can still differ between
 * the two. With none saved the rail cannot see older runs, so on both the
 * latest completed run with categories leads (largest first, ties by name),
 * then categories found only in older completed runs, oldest run first.
 * Runs that are pending, running or failed count for nothing: a newer run
 * that has not completed never moves the colours of results on screen.
 */
export function reportColorOrder(config, { extra = [] } = {}) {
  const latest = config?.latest_run;
  const runs = config?.runs || (latest ? [latest] : []);
  const taxonomy = config?.taxonomy;
  if (taxonomy?.tops?.length) return buildColorOrder({ taxonomy, runs, extra });
  // Newest first; runs with the same time keep the report's own order.
  const [newest, ...older] = runs
    .filter(hasResults)
    .sort((a, b) => new Date(b.created_at) - new Date(a.created_at));
  // The latest completed run, then the older ones, oldest first.
  const lead = [newest, ...older.reverse()]
    .filter(Boolean)
    .flatMap((run) => [...runTops(run)].sort(byCountThenName));
  return buildColorOrder({ lead, extra });
}

/**
 * A rail card's bar: the latest run in the report's colours, once it has
 * completed. A list item carries no other run, so while the latest is
 * pending, running or failed there is nothing to draw. Equal counts keep
 * slot order, so the topics the card shows before Other are the ones the
 * report colours first. `foldBySize` is passed on to buildSegments.
 */
export function railSegments(
  config,
  { mode = "light", max, foldBySize = false } = {},
) {
  const run = config?.latest_run;
  if (run?.status !== "completed") return [];
  return buildSegments(runTops(run), {
    order: reportColorOrder(config),
    mode,
    max,
    foldBySize,
  });
}

/**
 * The hue of a category's slot, or null past the last hue. `hub` reads the
 * hub's twelve (see HUB_CATEGORY_PALETTE); its first eight are the same.
 */
export function colorFor(id, order, mode = "light", { hub = false } = {}) {
  const palettes = hub ? HUB_CATEGORY_PALETTE : CATEGORY_PALETTE;
  const palette = palettes[mode] || palettes.light;
  const slot = order.indexOf(id);
  if (slot < 0 || slot >= palette.length) return null;
  return palette[slot];
}

/**
 * Size-folded segments: the largest categories by name, whatever their slot
 * (eight, or fewer so the bar keeps to `max` segments), largest first and
 * equal counts in slot order; the smaller ones as one grey "N more"; then
 * what matched no category as Other, so Other means only that. A category
 * keeps its slot's colour from the hub's twelve, so one past the eighth slot
 * still has a hue of its own; only past the twelfth does it take the neutral
 * mark. A remainder of one is drawn as that category, never as "1 more".
 */
function sizeFoldedSegments(items, { order, mode, max }) {
  const total = items.reduce((sum, item) => sum + (item.count || 0), 0);
  const grey = OTHER_COLOR[mode] || OTHER_COLOR.light;
  const slotOf = (id) => {
    const slot = order.indexOf(id);
    return slot < 0 ? order.length : slot;
  };
  const sorted = [...items].sort(
    (a, b) => byCountDesc(a, b) || slotOf(a.id) - slotOf(b.id),
  );
  const named = sorted.filter((item) => !isMutedCategory(item));
  const unmatched = sorted.filter((item) => isMutedCategory(item));
  const countOf = (list) =>
    list.reduce((sum, item) => sum + (item.count || 0), 0);
  const otherCount = countOf(unmatched);
  let keep = Math.min(named.length, IDENTITY_SLOT_LIMIT);
  if (max) {
    // Room for the categories once Other has its segment; when they don't
    // all fit, one of those goes to "N more".
    const room = Math.max(0, max - (otherCount > 0 ? 1 : 0));
    if (named.length > room) keep = Math.min(keep, Math.max(0, room - 1));
  }
  if (named.length - keep === 1) keep += 1;
  const segments = named.slice(0, keep).map((item) => ({
    ...item,
    color: colorFor(item.id, order, mode, { hub: true }) || grey,
  }));
  const rest = named.slice(keep);
  const restCount = countOf(rest);
  if (restCount > 0)
    segments.push({
      id: REST_ID,
      name: `${rest.length} more`,
      count: restCount,
      members: rest,
      color: grey,
      muted: true,
    });
  if (otherCount > 0) {
    // A lone unmatched category keeps its own id and name.
    const single = unmatched.length === 1 ? unmatched[0] : null;
    segments.push({
      id: single?.id || OTHER_ID,
      name: single?.name || "Other",
      count: otherCount,
      members: unmatched,
      color: grey,
      muted: true,
    });
  }
  return segments.map((segment) => ({
    ...segment,
    share: total ? segment.count / total : 0,
  }));
}

/**
 * Stacked-bar segments, largest first, with the grey "Other" last. Equal
 * counts go in slot order, so a capped legend keeps the first slots. `max`
 * caps the coloured segments (the rest fold into Other) — a card legend
 * shows four or five, the report shows every coloured slot. `foldBySize`
 * names the largest categories instead (see sizeFoldedSegments).
 */
export function buildSegments(
  items = [],
  { order = [], mode = "light", max, foldBySize = false } = {},
) {
  if (foldBySize) return sizeFoldedSegments(items, { order, mode, max });
  const total = items.reduce((sum, item) => sum + (item.count || 0), 0);
  const colored = [];
  const other = { id: OTHER_ID, name: "Other", count: 0, members: [] };
  const slotOf = (id) => {
    const slot = order.indexOf(id);
    return slot < 0 ? order.length : slot;
  };
  const bySizeThenSlot = (a, b) =>
    byCountDesc(a, b) || slotOf(a.id) - slotOf(b.id);
  [...items].sort(bySizeThenSlot).forEach((item) => {
    const identified =
      !isMutedCategory(item) && hasIdentitySlot(item.id, order);
    const color =
      colorFor(item.id, order, mode) || OTHER_COLOR[mode] || OTHER_COLOR.light;
    if (
      identified &&
      (!max || colored.length < max - 1 || items.length <= max)
    ) {
      colored.push({ ...item, color });
    } else {
      other.count += item.count || 0;
      other.members.push(item);
    }
  });
  const segments = [...colored];
  if (other.count > 0) {
    // A lone folded category keeps its own name.
    const single = other.members.length === 1 ? other.members[0] : null;
    segments.push({
      ...other,
      id: single?.id || OTHER_ID,
      name: single?.name || "Other",
      color: OTHER_COLOR[mode] || OTHER_COLOR.light,
      muted: true,
    });
  }
  return segments.map((segment) => ({
    ...segment,
    share: total ? segment.count / total : 0,
  }));
}

/**
 * One stacked row per completed run, oldest first, for the "Across runs"
 * chart. Category ids are stable across runs that share a frozen taxonomy.
 */
export function buildTrend(
  runs = [],
  { order = [], mode = "light", max } = {},
) {
  return [...runs]
    .filter((run) => run.status === "completed" && run.distribution?.length)
    .sort((a, b) => new Date(a.created_at) - new Date(b.created_at))
    .map((run) => ({
      runId: run.id,
      createdAt: run.created_at,
      count:
        run.analysed_count ||
        runTops(run).reduce((sum, item) => sum + item.count, 0),
      segments: buildSegments(runTops(run), { order, mode, max }),
    }));
}

const sameName = (a, b) => {
  const name = (category) =>
    String(category?.name || "")
      .trim()
      .toLowerCase();
  return Boolean(name(a)) && name(a) === name(b);
};

const isEmpty = (value) =>
  value == null || value === "" || (Array.isArray(value) && value.length === 0);

/**
 * A top whose only subcategory has the same name (a report with three or
 * fewer themes makes each theme its own top) is one category, not
 * "Refunds › Refunds". Returns the categories with each such sub folded into
 * its top (the top keeps its id and units, and takes the sub's description,
 * notes or insight where it has none) and `echoes`, sub id → top id, so
 * anything that names the sub resolves to the top.
 */
export function mergeEchoedSubcategories(categories = []) {
  const byId = new Map(categories.map((c) => [c.id, c]));
  const echoes = new Map();
  const merged = new Map();
  categories
    .filter((c) => c.level === 1)
    .forEach((top) => {
      const childIds =
        top.children ||
        categories.filter((c) => c.parent_id === top.id).map((c) => c.id);
      const children = childIds.map((id) => byId.get(id)).filter(Boolean);
      if (children.length !== 1 || !sameName(top, children[0])) return;
      const sub = children[0];
      const one = { ...top, children: [], has_children: false };
      ["description", "insight", "notable"].forEach((key) => {
        if (isEmpty(one[key]) && !isEmpty(sub[key])) one[key] = sub[key];
      });
      merged.set(top.id, one);
      echoes.set(sub.id, top.id);
    });
  if (!echoes.size) return { categories, echoes };
  return {
    categories: categories
      .filter((c) => !echoes.has(c.id))
      .map((c) => merged.get(c.id) || c),
    echoes,
  };
}

/** The categories for some ids, each once, skipping ids not in the run. */
export const categoriesFor = (ids = [], categoriesById) => {
  const seen = new Set();
  return ids
    .map((id) => categoriesById.get(id))
    .filter((category) => {
      if (!category || seen.has(category.id)) return false;
      seen.add(category.id);
      return true;
    });
};

/** Rows of the categories table: tops with their children nested. */
export function buildCategoryTree(categories = []) {
  const byId = new Map(categories.map((c) => [c.id, c]));
  const tops = categories.filter((c) => c.level === 1);
  return tops.map((top) => {
    const childIds =
      top.children ||
      categories.filter((c) => c.parent_id === top.id).map((c) => c.id);
    const children = childIds.map((id) => byId.get(id)).filter(Boolean);
    // A top whose only child is itself (same name, or a child with no name
    // of its own) reads as one level. A lone sub always has its top's count
    // (subs split their top's items), so the count can't tell: an "Emerging"
    // top holding one real theme keeps it.
    const single =
      children.length === 1 &&
      (sameName(top, children[0]) || !String(children[0].name || "").trim());
    return {
      ...top,
      childRows: single ? [] : children,
      expandable: Boolean(top.has_children) && !single && children.length > 0,
    };
  });
}

const SORTERS = {
  count: (c) => c.stats?.count ?? 0,
  users: (c) => c.stats?.users ?? 0,
  failure: (c) => c.stats?.failure_rate ?? -1,
  unresolved: (c) => c.stats?.unresolved_rate ?? -1,
  sentiment: (c) => c.stats?.sentiment ?? -1,
  notable: (c) => c.notable?.length ?? 0,
  share: (c) => c.stats?.count ?? 0,
  sessions: (c) => c.stats?.sessions ?? 0,
  latency: (c) => c.stats?.latency_ms ?? -1,
  cost: (c) => c.stats?.cost ?? -1,
  errors: (c) => c.stats?.error_rate ?? -1,
};

/** Sort tops and, within each, their children; muted rows always sink. */
export function sortCategoryTree(tree, key = "count", direction = "desc") {
  const value = SORTERS[key] || SORTERS.count;
  const sign = direction === "asc" ? 1 : -1;
  const compare = (a, b) => {
    const muted = Number(isMutedCategory(a)) - Number(isMutedCategory(b));
    if (muted) return muted;
    return (
      sign * (value(a) - value(b)) ||
      (b.stats?.count ?? 0) - (a.stats?.count ?? 0)
    );
  };
  return [...tree]
    .sort(compare)
    .map((row) => ({ ...row, childRows: [...row.childRows].sort(compare) }));
}

/**
 * The categories the trend names, eight at most. First each one with a hue
 * in the report's order, and each of the report's saved categories, so a
 * category has the same name and colour on the card, in the report and in
 * the trend; then the rest from the oldest run on, so older runs keep names
 * of their own. Only categories of the runs drawn (`completed`, oldest first)
 * and in the order take a name.
 */
function trendIdentities(completed, { order, taxonomy, mode }) {
  const hues = (CATEGORY_PALETTE[mode] || CATEGORY_PALETTE.light).length;
  const known = new Set(order);
  const drawn = new Set();
  completed.forEach((run) =>
    runTops(run).forEach((item) => {
      if (!isMutedCategory(item) && known.has(item.id)) drawn.add(item.id);
    }),
  );
  const saved = new Set((taxonomy?.tops || []).map((top) => top.id));
  const named = new Set();
  const take = (id) => {
    if (drawn.has(id) && named.size < IDENTITY_SLOT_LIMIT) named.add(id);
  };
  order.forEach((id, slot) => {
    if (slot < hues || saved.has(id)) take(id);
  });
  completed.forEach((run) =>
    [...runTops(run)].sort(byCountThenName).forEach((item) => take(item.id)),
  );
  return named;
}

// The trend's series for the categories it does not name, with `foldRest`.
export const TREND_REST_NAME = "More categories";

/**
 * Series for the trend chart: the share of each top-level category in every
 * completed run, oldest first. A category keeps its slot colour on every
 * run; one the trend does not name (see trendIdentities), or an unmatched
 * one, folds into Other. With `foldRest` (the Insights hub) a category the
 * trend does not name goes to a grey "More categories" series instead, so
 * Other is only what matched no category. `taxonomy` is the report's saved
 * categories.
 *   {series: [{id, name, color}],
 *    rows: [{runId, time, n, shares, counts, fresh}]}
 * `shares` and `counts` are keyed by series id; shares of a run sum to 1.
 * `fresh`: the run found its categories afresh, so its shares don't compare
 * with the runs before it.
 */
export function buildAreaSeries(
  runs = [],
  { order = [], mode = "light", taxonomy, foldRest = false } = {},
) {
  const completed = [...runs]
    .filter(hasResults)
    .sort((a, b) => new Date(a.created_at) - new Date(b.created_at));
  const named = trendIdentities(completed, { order, taxonomy, mode });
  const names = new Map();
  const used = new Set();
  let otherUsed = false;
  let restUsed = false;
  const rows = completed.map((run) => {
    const tops = runTops(run);
    const total = tops.reduce((sum, item) => sum + item.count, 0);
    const shares = {};
    const counts = {};
    tops.forEach((item) => {
      const muted = isMutedCategory(item);
      const identified = !muted && named.has(item.id);
      const rest = !identified && !muted && foldRest;
      const key = identified ? item.id : rest ? REST_ID : OTHER_ID;
      if (identified) {
        names.set(item.id, item.name);
        used.add(item.id);
      } else if (rest) restUsed = true;
      else otherUsed = true;
      counts[key] = (counts[key] || 0) + item.count;
    });
    Object.keys(counts).forEach((key) => {
      shares[key] = total ? counts[key] / total : 0;
    });
    return {
      runId: run.id,
      time: new Date(run.finished_at || run.created_at).getTime(),
      n: run.analysed_count || total,
      shares,
      counts,
      fresh: run.taxonomy_mode === "discover",
    };
  });
  // The hub's twelve with `foldRest`, so a series has the colour the hub's
  // bar and table give its category.
  const series = order
    .filter((id) => used.has(id))
    .map((id) => ({
      id,
      name: names.get(id),
      color:
        colorFor(id, order, mode, { hub: foldRest }) ||
        OTHER_COLOR[mode] ||
        OTHER_COLOR.light,
    }));
  if (restUsed)
    series.push({
      id: REST_ID,
      name: TREND_REST_NAME,
      color: OTHER_COLOR[mode] || OTHER_COLOR.light,
      muted: true,
    });
  if (otherUsed)
    series.push({
      id: OTHER_ID,
      name: "Other",
      color: OTHER_COLOR[mode] || OTHER_COLOR.light,
      muted: true,
    });
  return { series, rows };
}
