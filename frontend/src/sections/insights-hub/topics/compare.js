import { useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  fetchRun,
  useInsightsConfig,
  useInsightsRun,
} from "src/sections/projects/Insights/insightsApi";
import { useTopicsExploreEnabled } from "../topicsExploreFlag";
import { measureFor } from "./measures";
import { outcomesFromCounts } from "./topicsFromUnits";

// "Previous report": each topic's measure against the report's last completed
// run before the one shown.

const time = (value) => Date.parse(value ?? "") || 0;

// A report's run list holds its newest runs only: this many, as the config
// detail sends them.
export const RUN_LIST_LIMIT = 50;

// Run reads one lookup back through older runs may take, the shown run's own
// included. Past them it stops, and only a retry goes on from there.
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

const STOPPED = "The lookup of the report's earlier runs was stopped.";

const statusOf = (error) =>
  Number(error?.statusCode ?? error?.response?.status ?? 0);
// The run is gone: retired, or deleted.
const isGone = (error) => statusOf(error) === 404;
// An answer that stands: the run or report is gone, or no longer the
// caller's to read. Nothing read of it before is shown again.
const isRefused = (error) => [401, 403, 404].includes(statusOf(error));

/**
 * A lookup that has not answered yet: its reads ran out, or one failed
 * (`error`), at `next`, the run before `via`. A retry goes on from there.
 */
const unfinished = (found) =>
  Boolean(found && !found.run && (found.next || found.error));

/**
 * The report's last completed run before `run`, walking back one run detail
 * at a time, at most HISTORY_READS run reads a lookup, the shown run's own
 * included. `before` is what the last lookup found, and the answer is one of:
 *   { run, via }               the run, which `via`'s detail named; a lookup
 *                              after it reads that run again, by itself
 *   { run: null }              none: the report's first run is behind `run`
 *   { run: null, next, via }   unfinished: its reads ran out, or one failed
 *                              (`error`), at `next`, the run before `via`.
 *                              A lookup after it goes on from `next`; when
 *                              `next` is gone, from `via` read again, which
 *                              names the run before it now.
 * A failed read is part of the answer rather than thrown, so the query never
 * retries a lookup by itself; a stopped one (`signal`) reads no further.
 */
export async function findPreviousCompleted(run, signal, before = null) {
  let reads = 0;
  const read = async (id) => {
    if (signal?.aborted) throw signal.reason ?? new Error(STOPPED);
    reads += 1;
    const detail = await fetchRun(id, signal);
    if (signal?.aborted) throw signal.reason ?? new Error(STOPPED);
    return detail;
  };
  let next;
  let via;
  try {
    if (before?.run) {
      next = before.run.id;
      via = before.via;
      const again = await read(next);
      if (again?.status === "completed") return { run: again, via };
      const id = runBefore(again);
      via = next;
      next = id;
    } else if (before?.next) {
      ({ next, via } = before);
      if (isGone(before.error)) {
        // The run before `via` has gone since `via` was read: read again,
        // `via` names the run before it now, or none.
        next = runBefore(await read(via));
      }
    } else {
      via = run.id;
      next =
        run.previous_run_id === undefined
          ? runBefore(await read(run.id))
          : run.previous_run_id;
    }
    while (next) {
      if (reads === HISTORY_READS) return { run: null, next, via };
      // eslint-disable-next-line no-await-in-loop
      const older = await read(next);
      if (older?.status === "completed") return { run: older, via };
      const id = runBefore(older);
      via = next;
      next = id;
    }
    return { run: null };
  } catch (error) {
    if (signal?.aborted) throw error;
    return { run: null, next, via, error };
  }
}

// The link the shown run gave to the run before it: that run's id, null at
// the report's first run, or UNREAD when its detail did not say. A changed
// link is another lookup.
const UNREAD = { unread: true };
const linkOf = (run) =>
  run?.previous_run_id === undefined ? UNREAD : run.previous_run_id;

export const previousCompletedKey = (runId, link = UNREAD) => [
  "insights",
  "previous-completed",
  runId,
  link,
];
// Not walking: a key no lookup runs under.
const IDLE_KEY = previousCompletedKey(null, null);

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
  // Refused from the first failed read, while its retry is still under way.
  const configRefused = isRefused(detail.error ?? detail.failureReason);
  const listed = useMemo(
    () =>
      fromList && detail.data && !configRefused
        ? previousCompletedRun(detail.data, run)
        : null,
    [fromList, detail.data, configRefused, run],
  );
  const walking = fromList && listed === undefined;
  const queryClient = useQueryClient();
  const history = useQuery({
    // Off the walk the hook moves to a key no lookup runs under, so a lookup
    // under way loses its last reader and is stopped.
    queryKey: walking ? previousCompletedKey(run.id, linkOf(run)) : IDLE_KEY,
    queryFn: ({ queryKey, signal }) =>
      findPreviousCompleted(run, signal, queryClient.getQueryData(queryKey)),
    enabled: walking,
    // A run found is read again after a minute. Any other answer, none or
    // unfinished, never goes stale: only a retry (refetch) looks again, so
    // no refresh spends another lookup's reads by itself.
    staleTime: (query) => (query.state.data?.run ? 60_000 : Infinity),
    retry: false,
    meta: { errorHandled: true },
  });
  const found = walking ? history.data : undefined;
  // The walk has read the run already.
  const walked = found?.run || null;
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
  if (
    fromList &&
    configId &&
    (detail.isError || configRefused || listed === null)
  ) {
    retry = detail;
  } else if (walking) {
    retry = history;
  } else if (previousId) {
    retry = previousQuery;
  }
  const readingRun = Boolean(previousId) && !walked;
  // A refusal (the report or a run gone, or no longer the caller's) stands
  // over anything read before: neither the previous run nor its facts show,
  // from the first refused read on, a retry of it under way or not.
  const refused =
    on &&
    (configRefused ||
      isRefused(found?.error) ||
      (readingRun &&
        isRefused(previousQuery.error ?? previousQuery.failureReason)));
  return {
    previous: refused ? null : previous,
    baseline: refused ? null : baseline,
    isLoading:
      on &&
      !refused &&
      ((fromList && detail.isLoading) ||
        (walking && history.isLoading) ||
        (readingRun && previousQuery.isLoading)),
    isError:
      on &&
      (refused ||
        (fromList && detail.isError) ||
        (walking && (history.isError || unfinished(found))) ||
        (readingRun && previousQuery.isError)),
    refetch: () => (retry ? retry.refetch() : Promise.resolve()),
  };
}
