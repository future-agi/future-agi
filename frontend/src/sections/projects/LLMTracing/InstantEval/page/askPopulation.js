import { useMemo } from "react";
import { keepPreviousData, useQueries, useQuery } from "@tanstack/react-query";
import { useDebounce } from "src/hooks/use-debounce";
import { DATE_OPTIONS } from "src/sections/projects/LLMTracing/DateRangePill";
import {
  MAX_POPULATION,
  collectPopulation,
} from "src/sections/projects/observePopulation";
import {
  CUSTOM,
  datePresetOf,
  presetWindow,
  scopeApiFilters,
  withDate,
} from "src/sections/projects/observeScope";
import { formatCount } from "../instantEvalUnits";
import { estimateAsk } from "../useInstantEval";

// What a new question is about, as the server counts it: the view's rows
// (its filters and date window), or exactly the rows handed over by id.
// The count comes with what reading a sample or every row would cost: in
// credits where answers are billed (the server's per-answer rate), else in
// rows and time only.

// Ids one hand-over names, into this page or from it to Insights.
export const MAX_HANDOVER = 5000;
// Edits to the date or filters settle this long before the count is asked
// for again, so picking several values reads once.
export const SCOPE_SETTLE_MS = 300;
// A Users count that checks each user is counted a few seconds at a time:
// until it is exact, it is read again this often and shown as "N+".
export const COUNTING_POLL_MS = 2000;

/** The rows handed over by id, if any. */
export function handedIds(seed) {
  if (Array.isArray(seed?.population) && seed.population.length)
    return seed.population
      .filter((item) => item?.id)
      .map((item) => String(item.id));
  if (Array.isArray(seed?.ids) && seed.ids.length)
    return seed.ids.filter(Boolean).map(String);
  return null;
}

/** The sample sizes worth offering for a view of `count` rows. */
export const sampleSizes = (estimate) =>
  (estimate?.choices || [])
    .filter((choice) => choice.sample_size != null)
    .map((choice) => choice.sample_size);

/** The default choice: a sample of 1,000 above 1,000 rows, else every row. */
export const defaultChoice = (estimate) =>
  estimate?.default_sample_size ? estimate.default_sample_size : null;

/**
 * The largest sample one run can read of a view: its rows, within the run's
 * row limit (a user is read as several sessions).
 */
export function maxSampleSize(estimate) {
  if (!estimate) return 0;
  const perUnit = estimate.sessions_per_user || 1;
  const limit = Number.isFinite(estimate.max_rows)
    ? Math.floor(estimate.max_rows / perUnit)
    : Infinity;
  return Math.min(estimate.population ?? 0, limit);
}

/** A typed sample size as a whole number, or NaN. */
export const parseSampleSize = (text) =>
  /^\s*\d+\s*$/.test(String(text ?? "")) ? Number(text) : NaN;

/**
 * Why a typed sample size can't run, as the server says it, with the largest
 * that can: {message, max}, or null. Past a run's row limit, or (when that
 * isn't the limit) past the view's rows; while a Users count is still
 * climbing, only the row limit applies.
 */
export function sampleSizeProblem(size, estimate, { noun, plural }) {
  if (!Number.isInteger(size) || size < 1)
    return { message: "Choose a sample of at least 1.", max: null };
  const population = estimate?.population ?? 0;
  const perUnit = estimate?.sessions_per_user || 1;
  const maxRows = estimate?.max_rows ?? Infinity;
  const cap = Math.floor(maxRows / perUnit);
  if (estimate?.population_is_lower_bound || population > cap) {
    if (size <= cap) return null;
    const per =
      perUnit > 1
        ? ` (${cap.toLocaleString()} ${plural} at ${perUnit} sessions each)`
        : "";
    return {
      message: `One run reads at most ${maxRows.toLocaleString()} rows${per}; choose up to ${cap.toLocaleString()}.`,
      max: cap,
    };
  }
  if (size <= population) return null;
  const count = population.toLocaleString();
  return {
    message: `There ${population === 1 ? "is" : "are"} only ${count} ${
      population === 1 ? noun : plural
    } in this view; choose up to ${count}.`,
    max: population,
  };
}

/** The fixed sizes, plus the largest sample the credits left pay for. */
export function offeredSizes(estimate, questions = 1) {
  const count = estimate?.population ?? 0;
  const fits = choiceCost(estimate, null, questions)?.fitsSize;
  const sizes = [...sampleSizes(estimate)];
  if (fits > 0 && fits < count && !sizes.includes(fits)) {
    sizes.push(fits);
    sizes.sort((a, b) => a - b);
  }
  return sizes;
}

/**
 * What one answer costs, in credits, as the server bills it; null where
 * answers aren't billed (self-hosted, or no billing set up).
 */
export const creditsPerAnswer = (estimate) =>
  Number.isFinite(estimate?.credits_per_answer)
    ? estimate.credits_per_answer
    : null;

/**
 * One choice's cost for `questions` questions: rows read, credits (null when
 * not billed), time, whether it needs a confirm and whether the server would
 * take it at all.
 */
export function choiceCost(estimate, size, questions = 1) {
  if (!estimate) return null;
  const choices = estimate.choices || [];
  const all = choices.find((item) => item.sample_size == null);
  let choice = choices.find((item) => item.sample_size === size) || all;
  if (!choice) return null;
  const perUnit = estimate.sessions_per_user || 1;
  if (size != null && choice === all && all.rows_to_read) {
    // A size the server didn't cost (the largest sample the credits
    // fit): scaled from reading every row.
    const rows = Math.min(size, estimate.population) * perUnit;
    choice = {
      rows_to_read: rows,
      seconds_estimate:
        10 +
        Math.round(((all.seconds_estimate - 10) * rows) / all.rows_to_read),
    };
  }
  const rows = choice.rows_to_read;
  const q = Math.max(1, questions);
  const rate = creditsPerAnswer(estimate);
  const credits = rate == null ? null : rows * q * rate;
  // The credits left this month (null: no cap this view can reach), and
  // whether billing stops every run (a paused budget, an unpaid invoice).
  const check = estimate.credit_check || {};
  const creditsLeft = check.credits_left ?? null;
  const blocked = Boolean(check.blocked);
  const creditLimited =
    blocked ||
    (credits != null && creditsLeft != null && credits > creditsLeft + 1e-9);
  return {
    size,
    rows,
    credits,
    // The server's estimate is for one question; each adds its reads.
    seconds: 10 + Math.max(0, choice.seconds_estimate - 10) * q,
    needsConfirm: rows > estimate.confirm_rows,
    creditLimited,
    creditsLeft,
    blocked,
    // The largest sample the credits left pay for, in the view's unit.
    fitsSize:
      creditsLeft == null || blocked || !rate
        ? null
        : Math.min(
            estimate.population,
            Math.floor((creditsLeft + 1e-9) / (q * rate * perUnit)),
          ),
    allowed: rows > 0 && rows <= estimate.max_rows && !creditLimited,
  };
}

/** A scope's topic as the server reads it, `{lens, topic_id}`, or null. */
export const topicRef = (scope) =>
  scope?.topic?.topic_id
    ? { lens: scope.topic.lens, topic_id: scope.topic.topic_id }
    : null;

// The server's refusals to count a topic, worded for the person: Topics is
// off, the topic is no longer the project's, or the question asks about
// another unit than the one Topics counts. Asking again changes none of them.
const TOPIC_REFUSALS = new Set([
  "topics_off",
  "topic_not_found",
  "topic_unit_mismatch",
]);

/**
 * Why the server won't count a topic, in its own words, or null for any
 * other failure. The app's axios rejects with the response's error envelope;
 * a raw Axios error carries it under `response`.
 */
export function topicRefusal(error) {
  const data = error?.response?.data || error || {};
  if (!TOPIC_REFUSALS.has(data.code)) return null;
  const said = [data.message, data.detail, data.result].find(
    (text) => typeof text === "string" && text.trim(),
  );
  return said || null;
}

/**
 * The scope of a new question: the server's count and estimate for the
 * scope's rows (its filters and date window), for every unit of a topic in
 * its date window, or for exactly the rows handed over. Edits settle before
 * the count is read again, and the last count stays on screen while the next
 * one is read. When the server can't read the filters, the page collects the
 * newest rows itself and hands them over.
 */
export function useAskScope({ projectId, unit, scope, sampleSize = null }) {
  // A topic is counted by the server, in the window alone.
  const hasTopic = Boolean(topicRef(scope));
  const handed = useMemo(
    () => (scope?.ids?.length && !hasTopic ? scope.ids.map(String) : null),
    [scope?.ids, hasTopic],
  );
  // Users handed over are read inside the view's window, so its filters ride
  // along with their ids; other rows named by id need none.
  const users = unit === "users";
  // What a start sends too, so the count is for exactly that request.
  const read = useMemo(
    () => ({
      filters: handed && !users ? [] : scopeApiFilters(scope),
      search: users && !handed ? scope?.search || undefined : undefined,
      datePreset: handed ? undefined : datePresetOf(scope?.dateOption),
      label: scope?.label || undefined,
      topic: topicRef(scope) || undefined,
    }),
    [handed, users, scope],
  );
  const readKey = JSON.stringify(read);
  const settledKey = useDebounce(readKey, SCOPE_SETTLE_MS);
  const settled = useMemo(() => JSON.parse(settledKey), [settledKey]);
  const { filters, search, datePreset, label } = settled;
  const settledTopic = settled.topic;
  const query = useQuery({
    queryKey: [
      "ask-estimate",
      projectId,
      unit,
      handed ? handed.length : "",
      settledKey,
    ],
    enabled: Boolean(projectId),
    queryFn: async ({ signal }) => {
      try {
        const estimate = await estimateAsk({
          projectId,
          unit,
          filters,
          ids: handed ? handed.slice(0, MAX_HANDOVER) : undefined,
          topic: settledTopic,
          search,
          datePreset,
          label,
          signal,
        });
        return { estimate, fallbackIds: null };
      } catch (error) {
        const status = error?.response?.status ?? error?.statusCode;
        // A topic is never swapped for the view's newest rows.
        if (handed || settledTopic || status !== 422) throw error;
        // Filters the server can't count: read the newest rows the grid shows
        // and ask about exactly those.
        const population = await collectPopulation({
          unit,
          projectId,
          filters,
          search,
          limit: MAX_POPULATION,
          signal,
        });
        const ids = population.items.map((item) => item.id);
        const estimate = await estimateAsk({ projectId, unit, ids, signal });
        return {
          estimate: { ...estimate, view_total: population.total },
          fallbackIds: ids,
        };
      }
    },
    placeholderData: keepPreviousData,
    staleTime: 60_000,
    refetchInterval: (current) =>
      users && current.state.data?.estimate?.population_is_lower_bound
        ? COUNTING_POLL_MS
        : false,
    // Asked again once, unless the server refused the topic: that answer
    // stands.
    retry: (failures, error) => failures < 1 && !topicRefusal(error),
    meta: { errorHandled: true },
  });
  const ids = handed ? handed.slice(0, MAX_HANDOVER) : query.data?.fallbackIds;
  // The shown count is for the settled filters, which a start then sends.
  const updating = settledKey !== readKey || query.isPlaceholderData;
  const estimate = query.data?.estimate || null;

  // A size typed in: what reading that many costs, asked of the server like
  // the fixed sizes once the typing settles.
  const typedSize =
    Number.isInteger(sampleSize) &&
    sampleSize >= 1 &&
    sampleSize <= maxSampleSize(estimate)
      ? sampleSize
      : null;
  const settledSize = useDebounce(typedSize, SCOPE_SETTLE_MS);
  const sized = useQuery({
    queryKey: [
      "ask-estimate",
      projectId,
      unit,
      "",
      settledKey,
      "sample",
      settledSize,
    ],
    enabled:
      Boolean(projectId && estimate) &&
      settledSize != null &&
      !handed &&
      !query.data?.fallbackIds,
    queryFn: ({ signal }) =>
      estimateAsk({
        projectId,
        unit,
        filters,
        topic: settledTopic,
        search,
        datePreset,
        label,
        sampleSize: settledSize,
        signal,
      }),
    placeholderData: keepPreviousData,
    staleTime: 60_000,
    retry: 1,
    meta: { errorHandled: true },
  });
  const sizedEstimate =
    settledSize != null && sized.data && !sized.isPlaceholderData
      ? sized.data
      : null;

  return {
    estimate,
    ids: ids || null,
    handedOver: Boolean(handed),
    // The topic asked about ({lens, topic_id, name, total}): read by the
    // server, so nothing is handed over.
    topic: hasTopic ? scope.topic : null,
    tooMany: Boolean(handed && handed.length > MAX_HANDOVER),
    fallback: Boolean(query.data?.fallbackIds),
    // Still counting users: a start needn't wait, it counts them all.
    counting: users && Boolean(estimate?.population_is_lower_bound),
    filters,
    search,
    datePreset,
    label,
    isLoading: query.isLoading,
    isUpdating: updating,
    isError: query.isError,
    // Why the server won't count the topic, in its words (null otherwise).
    refusal: hasTopic && query.isError ? topicRefusal(query.error) : null,
    refetch: query.refetch,
    // The typed size's own estimate, once it is for that size. While it is
    // read (or if it can't be), the size is costed from reading every row.
    sample: {
      size: sizedEstimate ? settledSize : null,
      estimate: sizedEstimate,
      updating:
        typedSize != null && (settledSize !== typedSize || sized.isFetching),
    },
  };
}

/**
 * The view's estimate with a typed size costed as the server costs it: one
 * choice for that size among the fixed ones.
 */
export function withSampleChoice(estimate, sample) {
  if (!estimate || !sample?.estimate || sample.size == null) return estimate;
  const choice = {
    sample_size: sample.size,
    rows_to_read: sample.estimate.rows_to_read,
    seconds_estimate: sample.estimate.seconds_estimate,
    needs_confirm: sample.estimate.needs_confirm,
  };
  return {
    ...estimate,
    choices: [
      ...(estimate.choices || []).filter(
        (item) => item.sample_size !== sample.size,
      ),
      choice,
    ],
  };
}

// The date presets a scope's date menu offers, each of which is counted.
const COUNTED_PRESETS = DATE_OPTIONS.map((option) => option.key).filter(
  (key) => key !== CUSTOM,
);

/**
 * What each date preset would hold with the scope's filters (and a Users
 * search), as the server counts a question's rows: {"7D": "1,280"}. A
 * topic's rows are counted within the topic. Read only once `enabled`, so a
 * date menu that is never opened costs nothing, and never for rows handed
 * over by id; a count still being read, or that failed, is left out.
 */
export function usePresetCounts({ projectId, unit, scope, enabled }) {
  const users = unit === "users";
  const topic = topicRef(scope);
  const handed = Boolean(scope?.ids?.length) && !topic;
  const baseKey = JSON.stringify({
    filters: scope?.filters || [],
    search: users ? scope?.search || "" : "",
    topic: topic || null,
  });
  // Each window is resolved now, as a pick of it would be, and is part of
  // its count's key: a count read before midnight is never shown for the
  // next day's window.
  const windows = COUNTED_PRESETS.map((key) => presetWindow(key));
  const results = useQueries({
    queries: COUNTED_PRESETS.map((key, index) => ({
      queryKey: [
        "ask-preset-count",
        projectId,
        unit,
        key,
        baseKey,
        windows[index],
      ],
      enabled: Boolean(enabled && projectId && !handed),
      queryFn: ({ signal }) => {
        const next = withDate(scope, key, windows[index]);
        return estimateAsk({
          projectId,
          unit,
          filters: scopeApiFilters(next),
          topic: topic || undefined,
          search: users ? next.search || undefined : undefined,
          datePreset: datePresetOf(key),
          signal,
        });
      },
      staleTime: 60_000,
      // Users still being counted: read again until the count is exact, or
      // a read fails.
      refetchInterval: (current) =>
        users &&
        current.state.status !== "error" &&
        current.state.data?.population_is_lower_bound
          ? COUNTING_POLL_MS
          : false,
      retry: false,
      meta: { errorHandled: true },
    })),
  });
  const counts = {};
  COUNTED_PRESETS.forEach((key, index) => {
    const estimate = results[index]?.isError ? null : results[index]?.data;
    if (estimate)
      counts[key] = formatCount(
        estimate.population ?? 0,
        estimate.population_is_lower_bound,
      );
  });
  return counts;
}
