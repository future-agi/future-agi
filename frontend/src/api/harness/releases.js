import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef } from "react";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { harnessIdempotencyKey } from "src/api/harness/harness";
import { officialBenchmarkScoreFromApi } from "src/api/harness/publicBenchmarks.adapters";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

// Released environments, adaptation and run reports (environment-releases.md §7.5-§7.7).

export const listHarnessReleases = async () =>
  (await axios.get(apiPath("/simulate/api/harness-releases/"))).data;

// Takes `{suite_id | environment_id, agent_version_id, agent, name, idempotency_key}` and answers 202 with the
// hosted job it started; a completed adaptation creates the composed environment.
export const createHarnessAdaptation = async (payload) =>
  (await axios.post(apiPath("/simulate/api/harness-adaptations/"), payload))
    .data;

// Connects an agent version onto a Build from scratch environment in place: the same adaptation
// sent with `environment_id`, whose composition, once approved, is that environment.
export function useConnectAgentInPlace() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createHarnessAdaptation,
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.list() }),
    meta: { errorHandled: true },
  });
}

// Takes `{suite_id, name, change, idempotency_key}` (no agent) and answers 202 with the
// job that builds a private copy of the ready world with the change; the builder starts from it.
export const createHarnessCustomization = async (payload) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-releases/customize/"),
      payload,
    )
  ).data;

// Starts a copy whose design paused on an unanswered question again, from where it paused; the
// builder asks that question again. Answers 202 with the job.
export const continueHarnessCustomization = async (jobId) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-releases/customize/{job_id}/continue/", {
        job_id: jobId,
      }),
      {},
    )
  ).data;

// Takes `{suite_id, name, instructions, model, idempotency_key}` and answers 201 with the composed
// environment that runs our own agent on the suite (§6.4); there is no adaptation to wait for.
export const createHarnessHostedAgent = async (payload) =>
  (await axios.post(apiPath("/simulate/api/harness-hosted-agents/"), payload))
    .data;

// Takes `{name, requirements, modality, template_suite_id?, document_ids?, idempotency_key}` and
// answers 202 with the design job (§7.9): its builder designs and seals the environment.
export const createHarnessDesign = async (payload) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-environment-designs/"),
      payload,
    )
  ).data;

// One document for a design: answers 201 `{id, name, content_type, sha256, size}`.
export const uploadHarnessDesignDocument = async (
  file,
  { signal, onProgress } = {},
) => {
  const form = new FormData();
  form.append("file", file);
  return (
    await axios.post(
      apiPath("/simulate/api/harness-environment-designs/documents/"),
      form,
      {
        signal,
        onUploadProgress: ({ loaded, total }) => {
          if (total)
            onProgress?.(Math.min(99, Math.round((loaded / total) * 100)));
        },
      },
    )
  ).data;
};

// A design that stopped at an unanswered question carries on as a new design job.
export const continueHarnessDesign = async (id, payload) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-environment-designs/{id}/continue/", {
        id,
      }),
      payload,
    )
  ).data;

export const getHarnessRunReport = async (id, runId, baseline) =>
  (
    await axios.get(
      apiPath("/simulate/api/harness-environments/{id}/runs/{run_id}/report/", {
        id,
        run_id: runId,
      }),
      { params: baseline ? { baseline } : {} },
    )
  ).data;

// Takes `{suite_id, agent_version_id, pairing, progress_id?}` and answers how the agent fits the suite: its
// tools paired with the world's and the cases that pairing measures. Older code agents
// may first need a billed sandbox reading; this does not build an environment.
export const fitHarnessRelease = async (payload) =>
  (await axios.post(apiPath("/simulate/api/harness-releases/fit/"), payload))
    .data;

// Where a fit asked with `progress_id` has got: `{steps: [{key, label, state, detail}], done,
// total, current, failed}`. Every step is pending until the fit starts.
export const getHarnessFitProgress = async (progressId) =>
  (
    await axios.get(
      apiPath("/simulate/api/harness-releases/fit/progress/{progress_id}/", {
        progress_id: progressId,
      }),
    )
  ).data;

const FIT_PROGRESS_POLL_MS = MIN_FALLBACK_POLL_MS;

// A code agent's tools are read from its code a few minutes after it connects; until then the
// fit refuses with this code, so it's asked again for up to 10 minutes.
// Stop automatic polling after ten minutes; an explicit Retry starts a new wait.
const FIT_READ_POLL_MS = 10000;
const FIT_READ_POLLS = 60;
export const fitStillReading = (error, errorCount) =>
  ["agent_reading_pending", "agent_tools_unavailable"].includes(error?.error) &&
  errorCount < FIT_READ_POLLS;

export function useHarnessReleaseFit({ suiteId, agentVersionId, pairing }) {
  const queryClient = useQueryClient();
  const [progressId, setProgressId] = useState(null);
  const retryRequest = useRef(null);
  const pollStart = useRef({ key: null, count: 0 });
  const choice = `${suiteId}:${agentVersionId}`;
  const pollKey = `${choice}:${JSON.stringify(pairing || null)}`;
  if (pollStart.current.key !== pollKey) {
    pollStart.current = { key: pollKey, count: 0 };
  }
  const fitEnabled = Boolean(suiteId && agentVersionId);
  const fitQueryKey = [
    "harness-release-fit",
    suiteId,
    agentVersionId,
    pairing || null,
  ];
  const { connected, fallbackRefetchInterval: fitFallbackInterval } =
    useEnvironmentStatusSocket({
      enabled: fitEnabled,
      matches: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING &&
        event.agent_version_id === String(agentVersionId),
      onInvalidate: () => {
        queryClient.invalidateQueries({ queryKey: fitQueryKey });
      },
    });
  const query = useQuery({
    queryKey: fitQueryKey,
    queryFn: () => {
      const retryReading = retryRequest.current === choice;
      if (retryReading) retryRequest.current = null;
      const id = harnessIdempotencyKey();
      setProgressId(id);
      return fitHarnessRelease({
        suite_id: suiteId,
        agent_version_id: agentVersionId,
        progress_id: id,
        ...(pairing ? { pairing } : {}),
        ...(retryReading ? { retry_reading: true } : {}),
      });
    },
    enabled: fitEnabled,
    // Reopening the same selection can reuse a recent fit without another request.
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    // A changed pairing keeps the table in place while it is counted again; another suite or
    // version starts over.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[1] === suiteId &&
      previousQuery?.queryKey[2] === agentVersionId
        ? previous
        : undefined,
    retry: false,
    refetchInterval: (queryState) => {
      const active = fitStillReading(
        queryState.state.error,
        queryState.state.errorUpdateCount - pollStart.current.count,
      );
      // With the socket up too: the server times out a lost reading only when it
      // is asked, and the ten minutes are counted in refusals.
      if (connected && active) return FIT_READ_POLL_MS;
      return fitFallbackInterval(queryState, {
        active,
        baseMs: FIT_READ_POLL_MS,
      });
    },
    meta: { errorHandled: true },
  });
  const progressQueryKey = ["harness-release-fit-progress", progressId];
  const { fallbackRefetchInterval: progressFallbackInterval } =
    useEnvironmentStatusSocket({
      enabled: Boolean(progressId),
      matches: (event) =>
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.RELEASE_FIT &&
        event.progress_id === String(progressId),
      onInvalidate: () => {
        queryClient.invalidateQueries({ queryKey: progressQueryKey });
      },
    });
  // Read while the fit runs, and once more after it ends for the last step (or the failed one).
  const progress = useQuery({
    queryKey: progressQueryKey,
    queryFn: () => getHarnessFitProgress(progressId),
    enabled: Boolean(progressId),
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) =>
      progressFallbackInterval(queryState, {
        active: query.isFetching,
        baseMs: FIT_PROGRESS_POLL_MS,
      }),
    retry: false,
    meta: { errorHandled: true },
  });
  const { isFetching } = query;
  const { refetch: readProgress } = progress;
  useEffect(() => {
    if (progressId && !isFetching) readProgress();
  }, [progressId, isFetching, readProgress]);
  return {
    ...query,
    progress: progress.data || null,
    progressId,
    errorUpdateCount: query.errorUpdateCount - pollStart.current.count,
    retryReading: () => {
      pollStart.current.count = query.errorUpdateCount;
      retryRequest.current = choice;
      return query.refetch();
    },
  };
}

// Review the design: what an adaptation takes from the ready world, the pairing, the cases it
// measures, its policy conflicts and where it stands (`state`). Polled until it is ready, or until
// it's refused before it was ever read.
export const harnessAdaptationDesignKey = (id) => [
  "harness-adaptation-design",
  id,
];

export function useHarnessAdaptationDesign(id) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(id);
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB ||
        event.resource === ENVIRONMENT_UPDATE_RESOURCE.CONVERSATION) &&
      (event.job_id === String(id) || event.environment_id === String(id)),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: harnessAdaptationDesignKey(id),
      });
    },
  });

  return useQuery({
    queryKey: harnessAdaptationDesignKey(id),
    queryFn: async () =>
      (
        await axios.get(
          apiPath("/simulate/api/harness-adaptations/{id}/design/", { id }),
        )
      ).data,
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      const { data, error } = queryState.state;
      const done =
        ["ready", "failed"].includes(data?.state) ||
        (!data && error?.statusCode >= 400 && error.statusCode < 500);
      return fallbackRefetchInterval(queryState, {
        active: !done,
        baseMs: MIN_FALLBACK_POLL_MS,
        signature: `${data?.state ?? ""}|${data?.updated_at ?? ""}`,
      });
    },
    meta: { errorHandled: true },
  });
}

// Approve and build: answers the adaptation's approval once every case has been checked.
export const approveHarnessAdaptation = async (id) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-adaptations/{id}/approve/", { id }),
      {},
    )
  ).data;

export const HARNESS_RELEASES_KEY = ["harness-releases"];

export function useHarnessReleases({ enabled = true } = {}) {
  return useQuery({
    queryKey: HARNESS_RELEASES_KEY,
    queryFn: listHarnessReleases,
    select: (data) => (Array.isArray(data?.results) ? data.results : []),
    enabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
}

export const HARNESS_CATALOGUE_KEY = ["harness-catalogue"];

const cleanCatalogueParams = (params = {}) => {
  const cleaned = {};
  Object.entries(params).forEach(([key, value]) => {
    if (value == null) return;
    const trimmed = typeof value === "string" ? value.trim() : value;
    if (trimmed === "" || trimmed === "all") return;
    cleaned[key] = trimmed;
  });
  return cleaned;
};

export const listHarnessCatalogue = async (params = {}) =>
  (
    await axios.get(apiPath("/simulate/api/harness-releases/catalogue/"), {
      params: cleanCatalogueParams(params),
    })
  ).data;

export function useHarnessCatalogue(params = {}, { enabled = true } = {}) {
  const cleaned = cleanCatalogueParams(params);
  return useQuery({
    queryKey: [...HARNESS_CATALOGUE_KEY, cleaned],
    queryFn: () => listHarnessCatalogue(cleaned),
    enabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    placeholderData: (previous) => previous,
    meta: { errorHandled: true },
  });
}

export const addCatalogueOpenEnvironment = async (payload) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-releases/catalogue/open-environments/"),
      payload,
    )
  ).data;

export const recordCatalogueInterest = async (payload) =>
  (
    await axios.post(
      apiPath("/simulate/api/harness-releases/catalogue/interest/"),
      payload,
    )
  ).data;

export function useAddCatalogueOpenEnvironment() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: addCatalogueOpenEnvironment,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: HARNESS_CATALOGUE_KEY });
    },
    meta: { errorHandled: true },
  });
}

export function useRecordCatalogueInterest() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: recordCatalogueInterest,
    onSuccess: (response) => {
      if (response?.entry_key) {
        queryClient.setQueriesData(
          { queryKey: HARNESS_CATALOGUE_KEY },
          (existing) => {
            if (!existing || !Array.isArray(existing.results)) return existing;
            return {
              ...existing,
              results: existing.results.map((entry) =>
                entry.entry_key === response.entry_key
                  ? {
                      ...entry,
                      user_requested: true,
                      interest_count:
                        typeof response.interest_count === "number"
                          ? response.interest_count
                          : entry.interest_count,
                    }
                  : entry,
              ),
            };
          },
        );
      }
      queryClient.invalidateQueries({ queryKey: HARNESS_CATALOGUE_KEY });
    },
    meta: { errorHandled: true },
  });
}

export const harnessRunReportKey = (envId, runId, baseline) => [
  "harness-run-report",
  envId,
  runId,
  baseline || null,
];

export function useHarnessRunReport(
  envId,
  runId,
  baseline,
  { live = false } = {},
) {
  const queryClient = useQueryClient();
  const isEnabled = Boolean(envId && runId);
  const queryKey = harnessRunReportKey(envId, runId, baseline);
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled && live,
    matches: (event) =>
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN &&
        event.test_execution_id === String(runId)) ||
      (event.resource === ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB &&
        (event.job_id === String(envId) ||
          event.environment_id === String(envId))),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey });
    },
  });

  return useQuery({
    queryKey,
    queryFn: () => getHarnessRunReport(envId, runId, baseline),
    select: (data) =>
      data
        ? {
            ...data,
            officialBenchmarkScore: officialBenchmarkScoreFromApi(
              data.official_benchmark_score,
            ),
          }
        : data,
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      // Trials land while the run is live, and not every one sends an event.
      if (connected && live) return MIN_FALLBACK_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active: live,
        baseMs: MIN_FALLBACK_POLL_MS,
      });
    },
    retry: (count, error) =>
      error?.statusCode !== 409 && error?.statusCode !== 404 && count < 2,
    meta: { errorHandled: true },
  });
}
