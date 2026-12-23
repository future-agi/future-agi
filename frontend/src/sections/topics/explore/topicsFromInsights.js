import { isMutedCategory } from "src/sections/projects/Insights/insightsDistribution";
import {
  formatCount,
  formatDay,
} from "src/sections/projects/Insights/insightsFormat";

// Until Topics has a backend, each lens shows its newest finished Insights
// report in the shape of GET /tracer/topics/overview/, labelled a sample.

export const TOPIC_LENSES = [
  {
    id: "want",
    name: "What users want",
    insightsLens: "usage",
    description: "Groups sessions by what the user came to do",
  },
  {
    id: "short",
    name: "Where AI falls short",
    insightsLens: "failures",
    description: "Groups sessions by the way the AI fell short",
  },
  {
    id: "feel",
    name: "How users feel",
    insightsLens: "experience",
    description: "Groups sessions by how the user felt at the end",
  },
];

export const topicLens = (id) => TOPIC_LENSES.find((l) => l.id === id) ?? null;

// Session reports only; personas and custom reports are not shown.
export const isTopicSource = (config) =>
  config?.unit === "sessions" &&
  TOPIC_LENSES.some((l) => l.insightsLens === config.lens);

// Six outcomes to four; "unclear" is the unfilled end of a bar.
const OUTCOME_OF = {
  resolved: "resolved",
  partially_resolved: "partial",
  escalated: "escalated",
  unresolved: "unresolved",
  abandoned: "unresolved",
};

/** A config's newest completed run, from its run list or its latest run. */
export function finishedRun(config) {
  const runs = config?.runs ?? (config?.latest_run ? [config.latest_run] : []);
  return runs.find((run) => run.status === "completed") ?? null;
}

const time = (value) => Date.parse(value ?? "") || 0;

/**
 * Per lens id, `{config, run}`: the report with the newest finished run.
 * With none finished, the newest report and `run: null`. No report: null.
 */
export function pickSources(configs = []) {
  return Object.fromEntries(
    TOPIC_LENSES.map((lens) => {
      const [best = null] = configs
        .filter((c) => isTopicSource(c) && c.lens === lens.insightsLens)
        .map((config) => ({ config, run: finishedRun(config) }))
        .sort(
          (a, b) =>
            time(b.run?.finished_at) - time(a.run?.finished_at) ||
            time(b.config.latest_run?.created_at) -
              time(a.config.latest_run?.created_at),
        );
      return [lens.id, best];
    }),
  );
}

/**
 * How many topics a lens's newest finished report lists, as the overview
 * would (no "Other" or unmatched); null with no finished report.
 */
export function lensTopicCount(source) {
  const run = source?.run;
  if (!run) return null;
  if (run.distribution) {
    return run.distribution.filter((d) => !isMutedCategory(d)).length;
  }
  const categories = run.result?.categories;
  if (!categories) return null;
  const tops = categories.filter((c) => c.level === 1);
  return tops.filter((c) => !isMutedCategory(c)).length;
}

function outcomesOf(stats) {
  if (!Object.keys(stats?.outcomes ?? {}).length) return null;
  const out = { resolved: 0, partial: 0, escalated: 0, unresolved: 0 };
  Object.entries(stats.outcomes).forEach(([key, count]) => {
    if (OUTCOME_OF[key]) out[OUTCOME_OF[key]] += count || 0;
  });
  return out;
}

const resolution = (outcomes, sessions) =>
  outcomes && sessions ? outcomes.resolved / sessions : null;

/** A report category's resolution rate (0–1), or null without outcomes. */
export const categoryResolution = (category) =>
  resolution(outcomesOf(category?.stats), category?.stats?.count ?? 0);

// N is the sessions sampled; a lens may leave some out of its topics, so the
// topics' sessions can add up to less than N.
export const sampleOf = (config, run) => ({
  n: run.sample_size ?? run.analysed_count ?? 0,
  as_of: run.finished_at ?? run.created_at,
  report_id: config.id,
  run_id: run.id,
});

// "Oct 15", or "Oct 15, 2025" outside the current year.
export function asOfDay(value, now = new Date()) {
  const day = formatDay(value);
  const year = new Date(value).getFullYear();
  return day && year !== now.getFullYear() ? `${day}, ${year}` : day;
}

export const sampleText = (sample, now) =>
  `From report · sample of ${formatCount(sample.n)} · as of ${asOfDay(sample.as_of, now)}`;

// The run's changes compare shares, not the measure, so measure.previous
// stays null; they only mark topics new since the previous run.
const newIds = (run) =>
  new Set(
    (run.result?.changes?.categories ?? [])
      .filter((c) => c.is_new)
      .map((c) => c.category_id),
  );

// The UTC day ("2026-10-15") of a time, as the report keys its daily counts.
const utcDay = (ms) => new Date(ms).toISOString().slice(0, 10);

// The first and last day of the [from, to) the run read; an end at midnight
// closes the day before. Null when the run kept no usable window.
const windowDays = (scope) => {
  const [from, to] = Array.isArray(scope?.window) ? scope.window : [];
  const start = Date.parse(from ?? "");
  const end = Date.parse(to ?? "");
  return start < end ? [utcDay(start), utcDay(end - 1)] : null;
};

// The window's last day, or the day the run drew its sample if that came
// first: a report run today has no counts for tomorrow.
const lastShownDay = (first, last, drawnAt) => {
  const drawn = Date.parse(drawnAt ?? "");
  if (!Number.isFinite(drawn)) return last;
  const day = utcDay(drawn);
  if (day < first) return first;
  return day < last ? day : last;
};

// Every day the trend can show, oldest first, so all topics share one time
// range and a quiet day reads as 0. A run with a window shows the window's
// days up to the day it drew its sample, so a topic that went quiet still runs
// to the report's last day, and a session dated before the window (by an
// earlier first turn) stays out. Without a window, the days with counts.
export const reportDays = (totals, categories, scope, drawnAt) => {
  const observed = [totals, ...categories.map((c) => c.stats)].flatMap(
    (stats) => Object.keys(stats?.daily ?? {}),
  );
  const bounds = windowDays(scope);
  if (!bounds) return [...new Set(observed)].sort();
  const [first, last] = bounds;
  const inside = observed.filter((day) => day >= first && day <= last);
  return [
    ...new Set([...inside, first, lastShownDay(first, last, drawnAt)]),
  ].sort();
};

// A topic with no daily counts keeps an empty series.
const sparklineOf = (daily, days) =>
  Object.keys(daily ?? {}).length
    ? days.map((date) => ({ date, value: daily[date] ?? 0 }))
    : [];

function toTopic(category, isNew, days) {
  const stats = category.stats ?? {};
  const outcomes = outcomesOf(stats);
  return {
    id: category.id,
    name: category.name,
    parent_id: category.parent_id ?? null,
    status: category.status ?? "active",
    origin: "discovered",
    sessions: stats.count ?? 0,
    share: stats.share ?? 0,
    outcomes,
    sentiment: null,
    measure: {
      value: resolution(outcomes, stats.count),
      previous: null,
      delta: null,
      q: null,
    },
    sparkline: sparklineOf(stats.daily, days),
    chips: isNew ? ["new"] : [],
    has_children: Boolean(category.has_children),
  };
}

/**
 * One lens's overview from a finished run, in the shape of
 * GET /tracer/topics/overview/ (no taxonomy version: reports keep none).
 */
export function topicsOverview(lensId, config, run) {
  const tops = (run.result?.categories ?? []).filter((c) => c.level === 1);
  const totals = run.result?.totals ?? {};
  const sessions = totals.count ?? run.analysed_count ?? 0;
  const fresh = newIds(run);
  const listed = tops.filter((c) => !isMutedCategory(c));
  // The sample is drawn just before the run is created.
  const days = reportDays(totals, listed, run.scope, run.created_at);
  return {
    lens: lensId,
    taxonomy_version: null,
    source: "insights_report",
    sample: sampleOf(config, run),
    measure: {
      id: "resolution_rate",
      label: "Resolution rate",
      unit: "pct",
      higher_is_better: true,
    },
    topics: listed
      .map((c) => toTopic(c, fresh.has(c.id), days))
      .sort((a, b) => b.sessions - a.sessions),
    other: {
      sessions: tops
        .filter(isMutedCategory)
        .reduce((sum, c) => sum + (c.stats?.count ?? 0), 0),
    },
    totals: {
      sessions,
      measure: { value: resolution(outcomesOf(totals), sessions) },
    },
  };
}
