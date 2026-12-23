import { useContext, useEffect, useMemo, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import {
  fitStillReading,
  useHarnessReleaseFit,
} from "src/api/harness/releases";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  readByEnvironmentText,
  stillCheckingText,
} from "src/sections/agent-playground/connected/detail/preflightFixes";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  MIN_FALLBACK_POLL_MS,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

// "Use with my agent"'s version pick and fit check, shared with an environment's Connect agent.

const VERSION_CHECK_POLL_MS = MIN_FALLBACK_POLL_MS;

const anyVersionPending = (data) =>
  (data?.pages || []).some((page) =>
    (page?.results || []).some(
      (v) => v.preflight_status === "pending" || v.reading_environment,
    ),
  );

export const versionNotReadyText = (version) => {
  if (!version) return null;
  const label = version.version_name_display || `v${version.version_number}`;
  if (version.preflight_status === "pending") {
    return stillCheckingText(label, version.check_step);
  }
  if (version.reading_environment) {
    return readByEnvironmentText(label, version.reading_environment.name);
  }
  if (version.preflight_status === "failed") {
    const reason = (version.check_failure?.message || "")
      .trim()
      .replace(/\.$/, "");
    return reason
      ? `${label} failed its check: ${reason}. Fix it on the Agents page to use it here.`
      : `${label} failed its check. Fix it on the Agents page to use it here.`;
  }
  return null;
};

/* The version adapted: the agent's active (production) version, else its latest. Versions come a
   page at a time, newest first, so pages are read until the active one is found. */
export function useAdaptedVersion(agentId) {
  const queryClient = useContext(QueryClientContext);
  const { connected, fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: Boolean(agentId),
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.VERSIONING &&
      event.agent_definition_id === String(agentId),
    onInvalidate: () => {
      queryClient?.invalidateQueries({
        queryKey: ["agent-definition-versions", agentId],
      });
    },
  });
  const {
    data,
    isLoading,
    isFetching,
    error,
    refetch,
    hasNextPage,
    fetchNextPage,
  } = useAgentDefinitionVersions({
    selectedAgentId: agentId,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (queryState) => {
      const active = anyVersionPending(queryState.state.data);
      // With the socket up too: when another environment ends its reading of the
      // version, the update names that environment, not this agent.
      if (connected && active) return VERSION_CHECK_POLL_MS;
      return fallbackRefetchInterval(queryState, {
        active,
        baseMs: VERSION_CHECK_POLL_MS,
      });
    },
  });
  const rows = useMemo(
    () => (data?.pages || []).flatMap((p) => p?.results || []),
    [data],
  );
  const active = rows.find((v) => v.is_active || v.status === "active");
  const more = Boolean(agentId && !active && hasNextPage);
  useEffect(() => {
    if (more && !isFetching && !error) fetchNextPage();
    // A page that lands within one render changes only `rows`.
  }, [more, rows, isFetching, error, fetchNextPage]);
  return {
    version: active || (more ? null : rows[0]) || null,
    isLoading: Boolean(agentId) && (isLoading || (more && !error)),
    error,
    refetch,
  };
}

/* How the agent fits the suite, and the last fit read for this suite and version: a pairing
   that can't be counted keeps its table. */
export function useFit(choice) {
  const query = useHarnessReleaseFit(choice);
  const key = `${choice.suiteId}:${choice.agentVersionId}`;
  const [last, setLast] = useState({ key: null, fit: null });
  useEffect(() => {
    if (query.data) setLast({ key, fit: query.data });
  }, [key, query.data]);
  const kept = last.key === key ? last.fit : null;
  return {
    fit: choice.agentVersionId ? query.data || kept : null,
    // False while the fit shown counts another pairing than the one asked for.
    counted: Boolean(query.data && !query.isPlaceholderData),
    isFetching: Boolean(query.isFetching),
    // A new or older code agent being prepared by the shared reader.
    reading:
      query.isError && fitStillReading(query.error, query.errorUpdateCount),
    error: query.isError ? query.error : null,
    retry: query.retryReading,
    // Where the fit has got while it runs, step by step (`AdaptProgress`).
    progress: query.progress,
    running: Boolean(query.isFetching && !query.isPlaceholderData),
  };
}
