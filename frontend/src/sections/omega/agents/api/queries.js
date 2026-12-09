import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";
import { retryRead } from "src/sections/omega/deployments/api/queries";

import { HOSTED_DEPLOYMENT_ID } from "../lib/links";
import { useAgentsApi } from "./AgentsApiContext";
import { agentListQuery } from "./hostedAgentsApi";

/**
 * React Query bindings for the agent registry. Hosted keys start with the
 * selected workspace, so switching workspace never shows another tenant's
 * rows; local keys carry the connected server instead. Each source is its own
 * query: one failing never hides the other.
 */
const LIST_POLL_MS = 30_000;

function useScope() {
  const { currentWorkspaceId } = useWorkspace();
  return currentWorkspaceId ?? "none";
}

export const agentKeys = {
  hosted: (scope, filters) => [
    "omega-agents",
    scope,
    "hosted",
    "list",
    agentListQuery(filters),
  ],
  hostedOne: (scope, id) => ["omega-agents", scope, "hosted", "agent", id],
  local: (server, filters) => [
    "omega-agents",
    "local",
    server,
    "list",
    agentListQuery(filters),
  ],
  localOne: (server, id) => ["omega-agents", "local", server, "agent", id],
  localRuns: (server, id) => ["omega-agents", "local", server, "runs", id],
  deployment: (scope, id) => ["omega-agents", scope, "deployment", id],
};

// Hosted reads retry as every Deployments read does (transient failures only,
// never a 401 or a 429). A local read is never asked again at once: a
// loopback server either answers or is not reachable from this page, and the
// poll and the Retry button cover the rest.
const retryHosted = retryRead;
const retryLocal = false;

/**
 * The hosted agents, filtered server-side. `options.refetchInterval` replaces
 * the 30 s poll (React Query's own forms: a number, false, or a function of
 * the query); the query key is the same either way.
 */
export function useHostedAgents(
  filters,
  { refetchInterval = LIST_POLL_MS } = {},
) {
  const api = useAgentsApi();
  const scope = useScope();
  return useQuery({
    queryKey: agentKeys.hosted(scope, filters),
    queryFn: ({ signal }) => api.hosted.list(filters, { signal }),
    retry: retryHosted,
    refetchInterval,
  });
}

/**
 * Keeps the local client's Studio frame (the bridge's hidden frame, or the
 * Studio tab's) for as long as the calling page is open.
 */
export function useLocalAgentsFrame(enabled = true) {
  const { local } = useAgentsApi();
  useEffect(() => {
    if (!enabled || typeof local.attach !== "function") return undefined;
    return local.attach();
  }, [enabled, local]);
}

/** The connected Omega server's agents (Studio's list, filtered here). */
export function useLocalAgents(filters) {
  const api = useAgentsApi();
  const server = api.local.server();
  return useQuery({
    queryKey: agentKeys.local(server, filters),
    queryFn: ({ signal }) => api.local.list(filters, { signal }),
    retry: retryLocal,
    refetchInterval: server ? LIST_POLL_MS : false,
  });
}

/** One agent's record from its source ("hosted" | "local"). */
export function useAgentRecord(source, id, { enabled = true } = {}) {
  const api = useAgentsApi();
  const scope = useScope();
  const local = source === "local";
  const server = local ? api.local.server() : null;
  return useQuery({
    queryKey: local
      ? agentKeys.localOne(server, id)
      : agentKeys.hostedOne(scope, id),
    queryFn: ({ signal }) =>
      local ? api.local.get(id, { signal }) : api.hosted.get(id, { signal }),
    retry: local ? retryLocal : retryHosted,
    enabled,
  });
}

/** A local agent's recent runs (GET /studio/v1/runs?agentId=). */
export function useLocalRuns(id, { enabled = true } = {}) {
  const api = useAgentsApi();
  const server = api.local.server();
  return useQuery({
    queryKey: agentKeys.localRuns(server, id),
    queryFn: ({ signal }) => api.local.runs(id, { signal }),
    retry: retryLocal,
    enabled,
  });
}

/**
 * A hosted deployment's detail, read through the Deployments client, for its
 * Observe link. Only for a real deployment id.
 */
export function useDeploymentObserve(deploymentId) {
  const api = useAgentsApi();
  const scope = useScope();
  const enabled =
    typeof deploymentId === "string" && HOSTED_DEPLOYMENT_ID.test(deploymentId);
  return useQuery({
    queryKey: agentKeys.deployment(scope, deploymentId),
    queryFn: () => api.deployments.get(deploymentId),
    enabled,
    retry: retryHosted,
  });
}

// A deployment page only wants the link: once the registry has refused or
// failed it is left alone rather than asked again every 30 s.
const pollUnlessFailed = (query) =>
  query.state.status === "error" ? false : LIST_POLL_MS;

/**
 * The hosted agent (and its environment) whose environment points at this
 * deployment, or null. Reads the hosted list through the same query as the
 * agents list, so every caller on a page shares one request. While that read
 * is loading or has failed there is no answer, so null: a deployment page
 * never shows registry errors.
 */
export function useHostedAgentForDeployment(deploymentId) {
  const { data } = useHostedAgents(undefined, {
    refetchInterval: pollUnlessFailed,
  });
  if (!deploymentId || !Array.isArray(data)) return null;
  for (const agent of data) {
    const environment = (agent.environments || []).find(
      (env) => env.deployment === deploymentId,
    );
    if (environment) return { agent, environment };
  }
  return null;
}
