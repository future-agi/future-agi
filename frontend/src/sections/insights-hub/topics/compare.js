import { useMemo } from "react";
import {
  useInsightsConfig,
  useInsightsRun,
} from "src/sections/projects/Insights/insightsApi";
import { useTopicsExploreEnabled } from "../topicsExploreFlag";
import { measureFor } from "./measures";
import { outcomesFromCounts } from "./topicsFromUnits";

// "Previous report": each topic's measure against the report's last completed
// run before the one shown.

const time = (value) => Date.parse(value ?? "") || 0;

/** The report's last completed run before `run`, from its run list. */
export function previousCompletedRun(config, run) {
  if (!run) return null;
  const before = time(run.created_at);
  const [previous = null] = (config?.runs ?? [])
    .filter(
      (r) =>
        r.id !== run.id &&
        r.status === "completed" &&
        time(r.created_at) < before,
    )
    .sort((a, b) => time(b.created_at) - time(a.created_at));
  return previous;
}

/**
 * A run's own stats for one category (or its totals) as topic facts. The
 * stats keep no p95 latency and no sentiment bands, so those stay null.
 */
export function factsFromStats(stats = {}) {
  const sessions = stats.count ?? 0;
  const cost = stats.cost ?? null;
  return {
    sessions,
    users: stats.users ?? null,
    outcomes: outcomesFromCounts(stats.outcomes),
    error_share: stats.error_rate ?? null,
    failure_share: stats.failure_rate ?? null,
    cost: {
      total: cost === null ? null : cost * sessions,
      per_session: cost,
    },
    latency: { p50: stats.latency_ms ?? null, p95: null },
    sentiment:
      stats.sentiment == null
        ? null
        : {
            avg: stats.sentiment,
            rated: null,
            negative: null,
            neutral: null,
            positive: null,
          },
    daily: Object.entries(stats.daily ?? {})
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([date, count]) => ({ date, sessions: count, resolution: null })),
    attributes: stats.attributes ?? {},
  };
}

/** A completed run as a baseline: facts per category id, and its totals. */
export function baselineFromRun(run) {
  const topics = {};
  (run.result?.categories ?? []).forEach((c) => {
    topics[c.id] = factsFromStats(c.stats);
  });
  return {
    run_id: run.id,
    as_of: run.finished_at ?? run.created_at,
    subset: false,
    topics,
    totals: factsFromStats(run.result?.totals),
  };
}

/**
 * An overview built by topicsFromUnits as a baseline, for comparing a
 * filtered view with the previous run's sessions under the same filter.
 */
export function baselineFromOverview(overview) {
  const topics = {};
  const add = (topic) => {
    topics[topic.id] = topic.facts;
    (topic.children ?? []).forEach(add);
  };
  overview.topics.forEach(add);
  return {
    run_id: overview.sample.run_id,
    as_of: overview.sample.as_of,
    subset: Boolean(overview.subset),
    topics,
    totals: overview.totals.facts,
  };
}

const difference = (value, previous) =>
  value === null || value === undefined || previous === null
    ? null
    : value - previous;

/**
 * The overview with each topic's `measure.previous` and `measure.delta`
 * against `baseline`, and, from the run's own comparison with its previous
 * run, `share_change` ({previous, delta, q, significant, is_new}). That
 * comparison tests shares, not the measure, so `measure.q` stays null.
 *
 * A whole report is no baseline for a filtered view (or the reverse): then
 * nothing is compared. The run's share changes cover every session, so a
 * filtered view gets none either.
 */
export function compareOverview(overview, run, baseline) {
  if (!overview) return overview;
  const measure = measureFor(overview.lens, overview.measure.id, run);
  // Without the overview's own measure (say a report attribute `run` lacks),
  // the previous value would be another measure's: compare nothing then.
  const sameMeasure = measure.id === overview.measure.id;
  const usable =
    Boolean(baseline) && Boolean(overview.subset) === Boolean(baseline.subset);
  const changes = run?.result?.changes;
  const sameRun =
    !changes?.previous_run_id ||
    !baseline ||
    String(changes.previous_run_id) === String(baseline.run_id);
  const shareChanges =
    !overview.subset && sameRun
      ? new Map((changes?.categories ?? []).map((c) => [c.category_id, c]))
      : new Map();
  const against = (value, facts) => {
    const previous =
      usable && sameMeasure && facts ? measure.value(facts) : null;
    return { previous, delta: difference(value, previous) };
  };
  const withPrevious = (topic) => {
    const change = shareChanges.get(topic.id);
    return {
      ...topic,
      measure: {
        ...topic.measure,
        ...against(topic.measure.value, baseline?.topics?.[topic.id]),
      },
      share_change: change
        ? {
            previous: change.previous_share ?? null,
            delta: change.delta ?? null,
            q: change.q ?? null,
            significant: Boolean(change.significant),
            is_new: Boolean(change.is_new),
          }
        : null,
      ...(topic.children ? { children: topic.children.map(withPrevious) } : {}),
    };
  };
  return {
    ...overview,
    compare: usable
      ? {
          kind: "previous_report",
          run_id: baseline.run_id,
          as_of: baseline.as_of,
        }
      : null,
    topics: overview.topics.map(withPrevious),
    totals: {
      ...overview.totals,
      measure: {
        ...overview.totals.measure,
        ...against(overview.totals.measure.value, baseline?.totals),
      },
    },
  };
}

/**
 * The "Previous report" baseline for `run` of `config`: the report's run
 * list, then its last completed run before this one. Reads only while the
 * explore views are on and `enabled`.
 */
export function usePreviousReport(config, run, { enabled = true } = {}) {
  const on = useTopicsExploreEnabled() && enabled && Boolean(run);
  const configId = config?.id ?? run?.config_id ?? null;
  const detail = useInsightsConfig(on ? configId : null);
  const previous = useMemo(
    () => (on ? previousCompletedRun(detail.data, run) : null),
    [on, detail.data, run],
  );
  const previousQuery = useInsightsRun(previous?.id ?? null);
  const data = previousQuery.data;
  const baseline = useMemo(
    () =>
      previous && data?.id === previous.id && data.status === "completed"
        ? baselineFromRun(data)
        : null,
    [previous, data],
  );
  return {
    previous,
    baseline,
    isLoading: on && (detail.isLoading || previousQuery.isLoading),
    isError: on && (detail.isError || previousQuery.isError),
    refetch: () =>
      detail.isError || !previous ? detail.refetch() : previousQuery.refetch(),
  };
}
