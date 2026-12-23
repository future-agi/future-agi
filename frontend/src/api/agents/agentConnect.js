import { useCallback, useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// Connecting a code agent on its own: scan a source for its agents, connect the
// one picked, and confirm what its first reading found.

export const SCAN_POLL_MS = 3000;

const unwrap = (data) => data?.result ?? data;

export const scanOpen = (scan) =>
  !scan || scan.status === "pending" || scan.status === "running";

export const mapScan = (raw) => ({
  id: raw.id,
  status: raw.status,
  kind: raw.kind,
  repository: raw.repository ?? null,
  ref: raw.ref ?? null,
  commitSha: raw.commit_sha ?? null,
  agents: (raw.agents ?? []).map((a) => ({
    name: a.name,
    subfolder: a.subfolder ?? "",
    entry: a.entry,
    entryOptions: Array.isArray(a.entry_options) ? a.entry_options : [],
    framework: a.framework ?? null,
    confidence: a.confidence,
    evidence: a.evidence ?? [],
    envNames: a.env_names ?? [],
    requiredEnvNames: a.required_env_names ?? [],
    requiredEnvChoices: Array.isArray(a.required_env_choices)
      ? a.required_env_choices
      : [],
    estimates: a.estimates ?? null,
    instrumentation: a.instrumentation ?? "none",
    codeProject: a.code_project ?? null,
    connectedAgentId: a.connected_agent_id ?? null,
  })),
  truncated: !!raw.truncated,
  error: raw.error ?? null,
  failure: raw.failure ?? null,
});

export function useStartScan() {
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (source) =>
      unwrap((await axios.post(endpoints.agentDefinitions.scan, source)).data),
  });
}

// Polls while the scan runs; stops on its result, its failure, or a request
// that errored, so a 404 or 500 is not asked again every few seconds.
export const scanPollInterval = (query) =>
  query?.state?.status !== "error" && scanOpen(query?.state?.data)
    ? SCAN_POLL_MS
    : false;

export function useAgentScan(scanId) {
  return useQuery({
    queryKey: ["agents", "scan", scanId],
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(endpoints.agentDefinitions.scanDetail(scanId), {
            signal,
          })
        ).data,
      ),
    select: mapScan,
    enabled: !!scanId,
    refetchInterval: scanPollInterval,
  });
}

export function useStopScan() {
  const queryClient = useQueryClient();
  const stop = useMutation({
    meta: { errorHandled: true },
    mutationFn: async (scanId) =>
      unwrap(
        (await axios.post(endpoints.agentDefinitions.scanStop(scanId), {}))
          .data,
      ),
  });
  const stopRef = useRef(stop.mutate);
  stopRef.current = stop.mutate;
  return useCallback(
    (scanId) => {
      if (!scanId) return;
      const known = queryClient.getQueryData(["agents", "scan", scanId]);
      if (known && !scanOpen(known)) return;
      stopRef.current(scanId);
    },
    [queryClient],
  );
}

export function useStopReplacedScan(scanId) {
  const stopScan = useStopScan();
  const previous = useRef(scanId);
  useEffect(() => {
    const old = previous.current;
    previous.current = scanId;
    if (old && old !== scanId) stopScan(old);
  }, [scanId, stopScan]);
  return stopScan;
}

// The connected agent a Vapi, Retell or LiveKit build would run on, with its key
// names as references; null when there is none.
export function useConnectedAgent(query) {
  return useQuery({
    queryKey: ["agents", "connected-lookup", query],
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(endpoints.agentDefinitions.connected, {
            params: query,
            signal,
          })
        ).data,
      ),
    select: (raw) =>
      raw?.agent_id
        ? {
            id: raw.agent_id,
            name: raw.agent_name || "",
            secretRefs: raw.secret_refs || {},
          }
        : null,
    enabled: !!query,
    staleTime: 30_000,
  });
}

export function useConnectAvailability() {
  return useQuery({
    queryKey: ["agents", "connect", "availability"],
    queryFn: async ({ signal }) =>
      unwrap(
        (
          await axios.get(endpoints.agentDefinitions.connectAvailability, {
            signal,
          })
        ).data,
      ),
    select: (raw) => ({
      readingEnabled: raw?.reading_enabled === true,
      githubAppConfigured:
        raw?.github_app_configured === undefined
          ? true
          : raw.github_app_configured === true,
      hostedRunnerReady:
        raw?.hosted_runner_ready === undefined
          ? true
          : raw.hosted_runner_ready === true,
      hostedRunnerBlockers: Array.isArray(raw?.hosted_runner_blockers)
        ? raw.hosted_runner_blockers
        : [],
    }),
    staleTime: Infinity,
  });
}

export function useConnectAgent() {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async (body) =>
      unwrap((await axios.post(endpoints.agentDefinitions.connect, body)).data),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ["agents", "connected"] }),
  });
}

export function useFoundCheck(agentId) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: async () =>
      unwrap(
        (await axios.post(endpoints.agentDefinitions.foundCheck(agentId), {}))
          .data,
      ),
    onSuccess: () =>
      Promise.all([
        queryClient.invalidateQueries({
          queryKey: ["agents", "detail", agentId],
        }),
        queryClient.invalidateQueries({
          queryKey: ["agents", "build-preflight", agentId],
        }),
      ]),
  });
}
