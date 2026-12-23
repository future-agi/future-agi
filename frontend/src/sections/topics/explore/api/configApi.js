import { useEffect, useMemo } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useDashboardFilterValues } from "src/hooks/useDashboards";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { useTopicSources } from "../topicsApi";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import { invalidateTopics, topicsKeys } from "./topicsKeys";

// A project's Topics settings and lifecycle (M04): the settings (E01, E02),
// the setup preview (E03, E04), turning Topics on and off (E05, E06) and new
// groupings (E30, E31, E32). Every apiPath call sits inside a function, as
// the generated surface lists the new paths only after wiring. Errors are
// the axios customError {statusCode, code, message}.

export const SETUP_POLL_MS = 2000;
export const SORTING_POLL_MS = 5000;
const NOT_RETRIED = new Set([402, 403, 404]);
const DEFAULT_UNIT = { one: "session", many: "sessions" };

const result = (response) => response?.data?.result;

/** The HTTP status of a failed request, or null. */
export function errorStatus(error) {
  const value = Number(error?.statusCode ?? error?.response?.status);
  return Number.isFinite(value) && value > 0 ? value : null;
}

/** The server's message for a refused request, else `fallback`. */
export function errorMessage(error, fallback) {
  const body = error?.response?.data ?? error ?? {};
  const message = body?.message ?? body?.detail ?? body?.result;
  return typeof message === "string" && message.trim() ? message : fallback;
}

/** The project's unit words: session/sessions, call/calls or run/runs. */
export function unitWords(config) {
  const label = config?.unit_label;
  if (label && typeof label === "object" && label.one && label.many) {
    return { one: label.one, many: label.many };
  }
  return DEFAULT_UNIT;
}

/** "Sessions": the many-word with a capital, for labels that start a line. */
export const capitalised = (word) =>
  word ? word.charAt(0).toUpperCase() + word.slice(1) : "";

// The statuses in which a project's Topics read live: running, sorting its
// first 30 days, or paused for credits.
const ACTIVE_STATUSES = new Set(["live", "paused_credits", "backfilling"]);

/** Whether the settings read says Topics is live for `projectId`. */
export function isTopicsActive(config, projectId) {
  return Boolean(
    config &&
      config.project_id === projectId &&
      ACTIVE_STATUSES.has(config.status),
  );
}

/** Whether Topics is still sorting: the first sort, or a new lens. */
export function isConfigSorting(config) {
  if (!config) return false;
  if (config.status === "backfilling") return true;
  // A re-sort after an edit (a split, an add) shows its progress on the
  // toolbar from coverage.sorting: it is read again while it runs, or the
  // toolbar keeps its first "Sorting 0%" as the rows fill in. A re-sort
  // only moves while Topics is live: turned off or paused, the open sort
  // never finishes, so it is not read again.
  if (config.status === "live" && config.coverage?.sorting != null) return true;
  return (config.lenses ?? []).some((lens) => lens?.sorting != null);
}

/**
 * The page Topics shows (CONTRACT §3.1): "setup", "previewing",
 * "backfilling", "live", "paused" or "bridge"; null while loading. A
 * settings read that fails (switch off, no licence, network) shows the
 * report bridge, never setup.
 */
export function topicsModeFrom({ config, configError, hasReport, loading }) {
  if (configError) return "bridge";
  if (loading || !config) return null;
  switch (config.status) {
    case "previewing":
    case "backfilling":
    case "live":
      return config.status;
    case "paused_credits":
      return "paused";
    case "off":
    default:
      if (hasReport == null) return null;
      return hasReport ? "bridge" : "setup";
  }
}

export async function fetchTopicsConfig(projectId, signal) {
  return result(
    await axios.get(apiPath("/tracer/topics/config/"), {
      params: { project_id: projectId },
      signal,
    }),
  );
}

/** E01: the project's Topics settings and what Topics has done so far. */
export function useTopicsConfig(projectId) {
  const fallback = useTopicsRefetchInterval(projectId);
  return useQuery({
    queryKey: topicsKeys.config(projectId),
    queryFn: ({ signal }) => fetchTopicsConfig(projectId, signal),
    enabled: Boolean(projectId),
    retry: (failures, error) =>
      !NOT_RETRIED.has(errorStatus(error)) && failures < 2,
    refetchInterval: (query) =>
      isConfigSorting(query?.state?.data) ? SORTING_POLL_MS : fallback,
    meta: { errorHandled: true },
  });
}

/** The page Topics shows for the project (see `topicsModeFrom`). */
export function useTopicsMode(projectId) {
  const configQuery = useTopicsConfig(projectId);
  const status = configQuery.data?.status;
  // Only a project with Topics off needs to know whether a report exists.
  const sources = useTopicSources(status === "off" ? projectId : null);
  const hasReport =
    status !== "off"
      ? false
      : sources.isLoading
        ? null
        : Object.values(sources.sources ?? {}).some(
            (source) => source?.run != null,
          );
  return topicsModeFrom({
    config: configQuery.data,
    configError: configQuery.isError,
    hasReport,
    loading: configQuery.isLoading,
  });
}

/** E02: save settings; the cached settings are replaced, then refreshed. */
export function useSaveTopicsConfig() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body) =>
      result(await axios.put(apiPath("/tracer/topics/config/"), body)),
    onSuccess: (saved, body) => {
      if (saved) {
        queryClient.setQueryData(topicsKeys.config(body.project_id), saved);
      }
      invalidateTopics(queryClient, body.project_id);
    },
    meta: { errorHandled: true },
  });
}

/** E03: `{project_id, scope_filters?, sample_size?}` → `{preview_id}`. */
export function useStartSetupPreview() {
  return useMutation({
    mutationFn: async (body) =>
      result(await axios.post(apiPath("/tracer/topics/setup/preview/"), body)),
    meta: { errorHandled: true },
  });
}

/**
 * How soon to read a preview again: every 2 s while it runs; a done setup
 * preview without its units per day once more (the server fills them on a
 * read); never once it failed or is complete.
 */
export function setupPollInterval(preview, reads = 0) {
  if (!preview) return SETUP_POLL_MS;
  if (preview.status === "failed") return false;
  if (preview.status === "running") return SETUP_POLL_MS;
  const setup = (preview.kind ?? "setup") === "setup";
  return setup && !(preview.daily ?? []).length && reads < 2
    ? SETUP_POLL_MS
    : false;
}

export const setupPreviewKey = (previewId) => [
  ...topicsKeys.all,
  "setup-preview",
  previewId,
];

/**
 * E04: a preview, read every 2 s while it runs. A done setup preview is read
 * once more for its units per day, which the server fills on that read.
 */
// The span attribute an environment is read from (sweep.py's), and the
// longest name the settings keep.
const ENVIRONMENT_KEY = "deployment.environment";
const ENVIRONMENT_MAX = 32;
const ENVIRONMENT_MAX_PAGES = 4;

/**
 * The environments the project's spans name (`[{value, count}]`), read from the
 * cursor-backed dashboard filter-values catalog rather than the 8-span
 * compatibility sample. Values arrive unordered; callers sort them.
 */
export function useProjectEnvironments(projectId, enabled = true) {
  const read = useDashboardFilterValues({
    propertyId: `custom_attribute:${ENVIRONMENT_KEY}`,
    metricName: ENVIRONMENT_KEY,
    metricType: "custom_attribute",
    projectIds: projectId ? [projectId] : [],
    source: "traces",
    attributeType: "string",
    enabled: Boolean(enabled && projectId),
  });
  const {
    hasNextPage,
    pageCount,
    isFetching,
    isError,
    isFetchNextPageError,
    tryStartNextPage,
  } = read;
  // A failed page stops the walk: the query has retry: false, and
  // tryStartNextPage is a new function each render, so without this check
  // every error render would send the same request again.
  const failed = isError || isFetchNextPageError;
  useEffect(() => {
    if (
      hasNextPage &&
      !isFetching &&
      !failed &&
      pageCount < ENVIRONMENT_MAX_PAGES
    ) {
      tryStartNextPage();
    }
  }, [hasNextPage, isFetching, failed, pageCount, tryStartNextPage]);
  const data = useMemo(
    () =>
      (read.data ?? [])
        .filter((row) => typeof row?.value === "string")
        .map((row) => ({ value: row.value.trim(), count: row.count ?? null }))
        .filter((row) => row.value && row.value.length <= ENVIRONMENT_MAX),
    [read.data],
  );
  return { ...read, data };
}

export function useSetupPreview(previewId) {
  return useQuery({
    queryKey: setupPreviewKey(previewId),
    queryFn: async ({ signal }) =>
      result(
        await axios.get(
          apiPath("/tracer/topics/setup/preview/{preview_id}/", {
            preview_id: previewId,
          }),
          { signal },
        ),
      ),
    enabled: Boolean(previewId),
    retry: (failures, error) =>
      !NOT_RETRIED.has(errorStatus(error)) && failures < 2,
    refetchInterval: (query) =>
      setupPollInterval(query?.state?.data, query?.state?.dataUpdateCount ?? 0),
    meta: { errorHandled: true },
  });
}

/** E05: `{project_id, preview_id, confirm: true}` turns Topics on. */
export function useEnableTopics() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body) =>
      result(await axios.post(apiPath("/tracer/topics/setup/enable/"), body)),
    onSuccess: (_, body) => invalidateTopics(queryClient, body.project_id),
    meta: { errorHandled: true },
  });
}

/**
 * E06: `{project_id}` turns Topics off; what was sorted is kept. The page
 * learns it is off at once, so the live page leaves before any of its
 * reads asks again (a project with Topics off answers them 409). Those
 * reads are only marked stale; the settings are read back to confirm,
 * without holding the caller (which closes its drawer first).
 */
export function useDisableTopics() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body) =>
      result(await axios.post(apiPath("/tracer/topics/setup/disable/"), body)),
    onSuccess: (_, body) => {
      const configKey = topicsKeys.config(body.project_id);
      queryClient.setQueryData(configKey, (before) =>
        before ? { ...before, status: "off", enabled: false } : before,
      );
      queryClient.invalidateQueries({
        queryKey: [...topicsKeys.all, body.project_id],
        refetchType: "none",
      });
      // All projects counts this project too: its reads (any params) load
      // fresh.
      queryClient.invalidateQueries({
        queryKey: topicsKeys.org().slice(0, 2),
      });
      queryClient.invalidateQueries({ queryKey: configKey });
    },
    meta: { errorHandled: true },
  });
}

/** E30: `{project_id, name, question, mode, labels, from?}` adds a grouping. */
export function useCreateLens() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (body) =>
      result(await axios.post(apiPath("/tracer/topics/lenses/"), body)),
    onSuccess: (_, body) => invalidateTopics(queryClient, body.project_id),
    meta: { errorHandled: true },
  });
}

/** E31: up to 10 real units and the group each one got. */
export function useLensPreview() {
  return useMutation({
    mutationFn: async (body) =>
      result(
        await axios.post(apiPath("/tracer/topics/lenses/preview/"), body),
      ) ?? { rows: [] },
    meta: { errorHandled: true },
  });
}

/** E32: the groups a grouping makes on a sample; read through E04. */
export function useLensGroupsPreview() {
  return useMutation({
    mutationFn: async (body) =>
      result(
        await axios.post(
          apiPath("/tracer/topics/lenses/preview-groups/"),
          body,
        ),
      ),
    meta: { errorHandled: true },
  });
}
