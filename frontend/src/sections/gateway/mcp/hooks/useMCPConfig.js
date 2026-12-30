import {
  useIsMutating,
  useQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { isCachedMCPRuntimeOff, useMCPRuntimeOff } from "./useMCPRuntimeOff";
import axios, { endpoints } from "src/utils/axios";

import {
  refreshGatewayConfig,
  useGatewayConfigWrite,
} from "../../providers/hooks/useGatewayConfig";
import { isMCPOffError } from "../utils";
import { readMCPStatus } from "./readMCPStatus";
import { retainMCPRuntimeRestriction } from "./mcpRuntimeState";

// An MCP list read. With MCP off for the deployment the list is empty: that is
// a state the status reports, so the read raises no error (and no toast). Any
// other failure, a gateway that is down included, stays an error.
async function readMCPList(url) {
  try {
    const { data } = await axios.get(url);
    return data.result;
  } catch (error) {
    if (isMCPOffError(error)) return [];
    throw error;
  }
}

export function useMCPStatus(gatewayId, { refetchOnMount } = {}) {
  return useQuery({
    ...(refetchOnMount !== undefined && { refetchOnMount }),
    queryKey: ["agentcc-mcp-status", gatewayId],
    queryFn: ({ signal }) => readMCPStatus(gatewayId, signal),
    structuralSharing: retainMCPRuntimeRestriction,
    enabled: Boolean(gatewayId),
    // Keep the initial mount deadline bounded; polling/manual refresh can retry.
    retry: false,
    retryOnMount: false,
    staleTime: 15000,
    refetchInterval: 30000,
  });
}

function useMCPList(
  gatewayId,
  kind,
  endpoint,
  interval,
  { enabled = true, meta } = {},
) {
  const client = useQueryClient();
  const runtimeOff = useMCPRuntimeOff(gatewayId);
  const queryKey = [`agentcc-mcp-${kind}`, gatewayId];
  return useQuery({
    queryKey,
    meta,
    // enabled=false does not guard manual refetch. Check the latest status too.
    queryFn: () =>
      !gatewayId || !enabled || isCachedMCPRuntimeOff(client, gatewayId)
        ? client.getQueryData(queryKey) || []
        : readMCPList(endpoint(gatewayId)),
    enabled: Boolean(gatewayId) && enabled && !runtimeOff,
    staleTime: interval / 2,
    refetchInterval: interval,
  });
}

export function useMCPTools(gatewayId, options) {
  return useMCPList(
    gatewayId,
    "tools",
    endpoints.gateway.mcpTools,
    30000,
    options,
  );
}

// MCP config writes go through useGatewayConfigWrite: a save the gateway did
// not apply (gateway_synced:false) is reported as such, never as a success.
const refreshMCPServers = (queryClient) =>
  refreshGatewayConfig(
    queryClient,
    ["agentcc-mcp-status"],
    ["agentcc-mcp-tools"],
  );

async function postForResult(url, body) {
  const { data } = await axios.post(url, body);
  return data.result;
}

export function useUpdateMCPServer() {
  return useGatewayConfigWrite(
    ({ gatewayId, serverId, config, addOnly = false }) =>
      postForResult(endpoints.gateway.updateMcpServer(gatewayId), {
        server_id: serverId,
        config,
        // A new server: Django refuses it when the ID is in use.
        ...(addOnly ? { add_only: true } : {}),
      }),
    refreshMCPServers,
  );
}

export function useRemoveMCPServer() {
  return useGatewayConfigWrite(
    ({ gatewayId, serverId }) =>
      postForResult(endpoints.gateway.removeMcpServer(gatewayId), {
        server_id: serverId,
      }),
    refreshMCPServers,
    { errorToast: "Could not remove the server. Try again." },
  );
}

// Django's refusal of a guardrails save made on stored settings that changed
// after they were read (409 mcp_guardrails_changed): nothing was written.
const MCP_GUARDRAILS_CHANGED = "mcp_guardrails_changed";

export const isMCPGuardrailsChanged = (error) =>
  (error?.response?.data?.code ?? error?.code) === MCP_GUARDRAILS_CHANGED;

// That refusal is rethrown without its `result`, which the app-wide
// MutationCache handler (utils/queryErrorHandler) would toast: the caller
// says it instead.
function rethrowGuardrailsChanged(error) {
  if (!isMCPGuardrailsChanged(error)) throw error;
  const changed = new Error(
    error?.response?.data?.message || error?.message || "",
  );
  changed.code = MCP_GUARDRAILS_CHANGED;
  throw changed;
}

// `base` is the stored settings the save was made on, left out when nothing
// was stored: Django refuses the save when they changed since.
export function useUpdateMCPGuardrails() {
  return useGatewayConfigWrite(
    ({ gatewayId, config, base }) =>
      postForResult(endpoints.gateway.updateMcpGuardrails(gatewayId), {
        config,
        ...(base !== undefined ? { base } : {}),
      }).catch(rethrowGuardrailsChanged),
    (queryClient) => refreshGatewayConfig(queryClient, ["agentcc-mcp-status"]),
  );
}

export function useMCPResources(gatewayId, options) {
  return useMCPList(
    gatewayId,
    "resources",
    endpoints.gateway.mcpResources,
    60000,
    options,
  );
}

export function useMCPPrompts(gatewayId, options) {
  return useMCPList(
    gatewayId,
    "prompts",
    endpoints.gateway.mcpPrompts,
    60000,
    options,
  );
}

const TOOL_RUN_KEY = ["mcp-tool-run"];

// `isPending` is true while any run waits for its answer: a runner that is
// closed and opened again must not send a second one.
export function useTestMCPTool({ meta } = {}) {
  const running = useIsMutating({ mutationKey: TOOL_RUN_KEY }) > 0;
  const run = useMutation({
    mutationKey: TOOL_RUN_KEY,
    // Offline, a run fails now. It is never kept and sent later.
    networkMode: "always",
    meta,
    mutationFn: async ({ gatewayId, name, arguments: args }) => {
      const { data } = await axios.post(
        endpoints.gateway.testMcpTool(gatewayId),
        { name, arguments: args || {} },
      );
      return data.result;
    },
  });
  return { ...run, isPending: run.isPending || running };
}

export function useReadMCPResource({ meta } = {}) {
  return useMutation({
    meta,
    mutationFn: async ({ gatewayId, uri }) => {
      const { data } = await axios.post(
        endpoints.gateway.readMcpResource(gatewayId),
        { uri },
      );
      return data.result;
    },
  });
}

export function useGetMCPPrompt({ meta } = {}) {
  return useMutation({
    meta,
    mutationFn: async ({ gatewayId, name, arguments: args }) => {
      const { data } = await axios.post(
        endpoints.gateway.getMcpPrompt(gatewayId),
        { name, arguments: args || {} },
      );
      return data.result;
    },
  });
}
