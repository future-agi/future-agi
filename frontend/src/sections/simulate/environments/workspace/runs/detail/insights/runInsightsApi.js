import { useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints, readQuery } from "src/utils/axios";
import {
  creditsFrom,
  fetchUnits,
} from "src/sections/projects/Insights/insightsApi";
import { isRunActive } from "src/sections/projects/Insights/insightsLenses";
import { buildConfig } from "src/sections/projects/Insights/insightsScope";
import { MAX_REPORT_CALLS } from "./runInsightsSource";

/*
  The run's Insights requests, all on the run's own routes
  (`/simulate/v3/test-executions/{id}/insights/...`). Observe's report routes
  don't serve a run's reports, so nothing here reaches them. Every response is
  {status, result}; the calls and hooks hand back `result`.
*/
const RUN_POLL_MS = 2000;
const LIST_POLL_MS = 5000;
// The units route's largest page.
const UNITS_MAX_PAGE = 200;

const routes = endpoints.runResultsV3;
const result = (response) => response?.data?.result;

export const runInsightsKeys = {
  all: (executionId) => ["run-insights", executionId],
  // One report sits under the list: refreshing the list refreshes it too.
  configs: (executionId) => ["run-insights", executionId, "configs"],
  config: (executionId, configId) => [
    "run-insights",
    executionId,
    "configs",
    configId,
  ],
  report: (executionId, runId) => [
    "run-insights",
    executionId,
    "report",
    runId,
  ],
  units: (executionId, runId) => ["run-insights", executionId, "units", runId],
  cost: (executionId) => ["run-insights", executionId, "cost"],
};

// The only fields a run report's setup takes; the server sets the rest.
const CONFIG_FIELDS = [
  "name",
  "lens",
  "question",
  "agent_description",
  "instructions",
  "attributes",
];

/** A report's setup as the run routes take it, from a builder draft. */
export function runConfigBody(draft) {
  const config = buildConfig(draft);
  return Object.fromEntries(
    CONFIG_FIELDS.filter((key) => config[key] !== undefined).map((key) => [
      key,
      config[key],
    ]),
  );
}

export const fetchRunConfigs = async (executionId, signal) =>
  result(await readQuery(routes.insightConfigs(executionId), { signal }))
    ?.configs || [];

export const fetchRunConfig = async (executionId, configId, signal) =>
  result(
    await readQuery(routes.insightConfig(executionId, configId), { signal }),
  );

export const fetchRunReport = async (executionId, runId, signal) =>
  result(await readQuery(routes.insightRun(executionId, runId), { signal }));

// Polling reads the last good data, so a failing read stops it until the
// person retries.
const whileReading = (isReading) => (query) =>
  query.state.status !== "error" && isReading(query.state.data)
    ? LIST_POLL_MS
    : false;

/** This run's saved reports, newest first, polled while one is reading. */
export function useRunInsightsConfigs(executionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: runInsightsKeys.configs(executionId),
    queryFn: ({ signal }) => fetchRunConfigs(executionId, signal),
    enabled: Boolean(executionId) && enabled,
    refetchInterval: whileReading((list) =>
      (list || []).some((c) => isRunActive(c.latest_run?.status)),
    ),
    meta: { errorHandled: true },
  });
}

/** One saved report with its runs, polled while its latest run reads. */
export function useRunInsightsConfig(executionId, configId) {
  return useQuery({
    queryKey: runInsightsKeys.config(executionId, configId),
    queryFn: ({ signal }) => fetchRunConfig(executionId, configId, signal),
    enabled: Boolean(executionId && configId),
    refetchInterval: whileReading((config) =>
      isRunActive(config?.latest_run?.status),
    ),
    meta: { errorHandled: true },
  });
}

/**
 * One report run: its progress, polled every two seconds while it reads,
 * then its findings. When it ends, the run's reports (the list and each
 * report) are read again.
 */
export function useRunReport(executionId, runId) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: runInsightsKeys.report(executionId, runId),
    queryFn: ({ signal }) => fetchRunReport(executionId, runId, signal),
    enabled: Boolean(executionId && runId),
    refetchInterval: (q) =>
      q.state.status !== "error" && isRunActive(q.state.data?.status)
        ? RUN_POLL_MS
        : false,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
  const status = query.data?.status;
  const previous = useRef(status);
  useEffect(() => {
    if (isRunActive(previous.current) && status && !isRunActive(status))
      queryClient.invalidateQueries({
        queryKey: runInsightsKeys.configs(executionId),
      });
    previous.current = status;
  }, [status, executionId, queryClient]);
  return query;
}

/**
 * Starts a report over every finished call of the run: a new one from the
 * builder's draft, or (with `configId`) another run of a saved one.
 * Resolves to {run_id, config_id}.
 */
export async function startRunReport({ executionId, draft, configId }) {
  const body = configId
    ? { config_id: configId }
    : { config: runConfigBody(draft) };
  // No abort signal: a start the server has received makes and charges its report, so Cancel
  // must not drop it (the list is read again once it answers).
  return result(await axios.post(routes.insightRuns(executionId), body));
}

/** How three of the run's finished calls (the server picks them) are read. */
export async function previewRunReport({ executionId, draft }, signal) {
  const data = result(
    await axios.post(
      routes.insightPreview(executionId),
      { config: runConfigBody(draft) },
      { signal },
    ),
  );
  return data?.units || [];
}

/**
 * How many calls a report on this run reads (all of its finished ones), the
 * most it may, and what it costs: {calls, maxCalls, credits}. A run the
 * server won't report on (not finished, no calls, too many) is refused with
 * its reason.
 */
export const fetchRunReportCost = async (executionId, signal) => {
  const data = result(
    await axios.post(routes.insightEstimate(executionId), {}, { signal }),
  );
  return {
    calls: data?.calls ?? 0,
    maxCalls: data?.max_calls ?? MAX_REPORT_CALLS,
    credits: creditsFrom(data),
  };
};

export function useRunReportCost(executionId, { enabled = true } = {}) {
  return useQuery({
    queryKey: runInsightsKeys.cost(executionId),
    queryFn: ({ signal }) => fetchRunReportCost(executionId, signal),
    enabled: Boolean(executionId) && enabled,
    staleTime: 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
}

/** Where a report run's analysed calls are read: citations use it too. */
export const runReportUnitsUrl = (executionId, runId) =>
  routes.insightRunUnits(executionId, runId);

/** Every analysed unit of a report run, paged at the route's maximum. */
export async function collectRunReportUnits(executionId, runId, signal) {
  const url = runReportUnitsUrl(executionId, runId);
  const units = [];
  for (let offset = 0; ; offset += UNITS_MAX_PAGE) {
    // eslint-disable-next-line no-await-in-loop
    const page = await fetchUnits(
      runId,
      { offset, limit: UNITS_MAX_PAGE },
      signal,
      url,
    );
    units.push(...(page.units || []));
    if (!page.units?.length || units.length >= (page.total || 0)) break;
  }
  return units;
}

/**
 * Every analysed unit of a completed report run (at most 500, one per call):
 * which category each call landed in, for a category's trials and a
 * finding's Debug and Improve.
 */
export const runReportUnitsQuery = (executionId, runId) => ({
  queryKey: runInsightsKeys.units(executionId, runId),
  queryFn: ({ signal }) => collectRunReportUnits(executionId, runId, signal),
  staleTime: 5 * 60_000,
  meta: { errorHandled: true },
});

export function useRunReportUnits(executionId, runId, { enabled = true } = {}) {
  return useQuery({
    ...runReportUnitsQuery(executionId, runId),
    enabled: Boolean(executionId && runId) && enabled,
  });
}

/**
 * A question about a finished report: {question, history: [{role,
 * content}]}. Resolves to the response's result ({answer, follow_ups}).
 */
export async function askRunReport(executionId, runId, body, signal) {
  return result(
    await axios.post(routes.insightRunAsk(executionId, runId), body, {
      signal,
    }),
  );
}
