import { useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  fetchRun,
  useInsightsConfig,
  useInsightsRun,
} from "src/sections/projects/Insights/insightsApi";
import { errorStatus } from "src/sections/projects/requestErrors";
import { useTopicsExploreEnabled } from "../topicsExploreFlag";
import { measureFor } from "./measures";
import { outcomesFromCounts } from "./topicsFromUnits";

// "Previous report": each topic's measure against the report's last completed
// run before the one shown.

const time = (value) => Date.parse(value ?? "") || 0;

// A report's run list holds its newest runs only: this many, as the config
// detail sends them.
export const RUN_LIST_LIMIT = 50;

// Maximum run details per history batch, including the starting run.
export const HISTORY_READS = 20;

/**
 * The report's last completed run before `run`, from its run list. Null when
 * there is none; undefined when a full list has none, since the run may be
 * older than the list reaches.
 */
export function previousCompletedRun(config, run) {
  if (!run) return null;
  const before = time(run.created_at);
  const runs = config?.runs ?? [];
  const [previous = null] = runs
    .filter(
      (r) =>
        r.id !== run.id &&
        r.status === "completed" &&
        time(r.created_at) < before,
    )
    .sort((a, b) => time(b.created_at) - time(a.created_at));
  if (previous || runs.length < RUN_LIST_LIMIT) return previous;
  return undefined;
}

const UNREADABLE = "The report's earlier runs could not be read.";

// The run before `detail`, as its run detail names it: null at the report's
// first run. A detail without the field cannot say.
function runBefore(detail) {
  const id = detail?.previous_run_id;
  if (id === undefined) throw new Error(UNREADABLE);
  return id;
}

// Resume at the next detail, or refresh the completed run already found.
async function readHistoryBatch(run, signal, cached) {
  let id = cached?.nextId ?? cached?.previous?.id ?? run.previous_run_id;
  if (id === undefined) id = run.id;
  let sourceId = cached?.sourceId ?? run.id;
  for (let reads = 0; id && reads < HISTORY_READS; reads += 1) {
    signal.throwIfAborted();
    let detail;
    try {
      // eslint-disable-next-line no-await-in-loop
      detail = await fetchRun(id, signal);
    } catch (error) {
      // On Retry, ask the run that supplied this link for its current one.
      if (id !== run.id && errorStatus(error) === 404) {
        return { nextId: sourceId };
      }
      throw error;
    }
    if (id !== run.id && detail?.status === "completed") {
      return { previous: detail, sourceId };
    }
    sourceId = id;
    id = runBefore(detail);
  }
  return id ? { nextId: id, sourceId } : { previous: null };
}

const readUnavailable = (query) =>
  query.isError || [401, 403, 404].includes(errorStatus(query.failureReason));

export const previousCompletedKey = (runId, previousRunId) => [
  "insights",
  "previous-completed",
  runId,
  { previousRunId },
];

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
 * The "Previous report" baseline for `run` (its run detail) of `config`: the
 * last completed run before this one. That is the run the report compared
 * itself with when it recorded one; else the newest earlier completed run in
 * the report's run list; else, past the list, the one a walk back through
 * older runs finds. Reads only while the explore views are on and `enabled`.
 */
export function usePreviousReport(config, run, { enabled = true } = {}) {
  const on = useTopicsExploreEnabled() && enabled && Boolean(run);
  const recordedId = run?.result?.changes?.previous_run_id ?? null;
  const fromList = on && !recordedId;
  const configId = config?.id ?? run?.config_id ?? null;
  const detail = useInsightsConfig(fromList ? configId : null);
  const configUnavailable = fromList && readUnavailable(detail);
  const listed = useMemo(
    () =>
      fromList && !configUnavailable && detail.data
        ? previousCompletedRun(detail.data, run)
        : null,
    [fromList, configUnavailable, detail.data, run],
  );
  const walking = fromList && listed === undefined;
  const client = useQueryClient();
  const history = useQuery({
    queryKey: walking
      ? previousCompletedKey(run.id, run.previous_run_id)
      : previousCompletedKey(null),
    queryFn: ({ queryKey, signal }) =>
      readHistoryBatch(run, signal, client.getQueryData(queryKey)),
    enabled: walking,
    retry: false,
    // An unfinished batch waits for an explicit retry.
    staleTime: (query) => (query.state.data?.nextId ? Infinity : 60_000),
    meta: { errorHandled: true },
  });
  // The walk has read the run already.
  const walked = (walking && history.data?.previous) || null;
  const previousId = (on && (recordedId ?? listed?.id ?? walked?.id)) || null;
  const previousQuery = useInsightsRun(walked ? null : previousId);
  const data = walked ?? previousQuery.data;
  const previous = useMemo(
    () => listed || (previousId ? { id: previousId } : null),
    [listed, previousId],
  );
  const baseline = useMemo(
    () =>
      previousId && data?.id === previousId && data.status === "completed"
        ? baselineFromRun(data)
        : null,
    [previousId, data],
  );
  // A retry reads again only the step that failed or found nothing, never a
  // read that is held back.
  let retry = null;
  if (fromList && configId && listed === null) {
    retry = detail;
  } else if (walking) {
    retry = history;
  } else if (previousId) {
    retry = previousQuery;
  }
  const unfinished = walking && Boolean(history.data?.nextId);
  const isError = Boolean(
    configUnavailable ||
      (walking && history.isError) ||
      (unfinished && !history.isFetching) ||
      (previousId && !walked && readUnavailable(previousQuery)),
  );
  return {
    previous: isError ? null : previous,
    baseline: isError ? null : baseline,
    isLoading:
      on &&
      (detail.isLoading ||
        history.isLoading ||
        (unfinished && history.isFetching) ||
        previousQuery.isLoading),
    isError,
    refetch: () => (retry ? retry.refetch() : Promise.resolve()),
  };
}
