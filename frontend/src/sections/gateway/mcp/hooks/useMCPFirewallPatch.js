import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

import { GATEWAY_CONFIG_QUERY_KEY } from "../../providers/hooks/gatewayConfigCache";

const ORG_CONFIG_QUERY_KEY = "agentcc-org-config";
const ORG_CONFIG_HISTORY_QUERY_KEY = "agentcc-org-config-history";
const REQUEST_CONFIG = { timeout: 30000 };

export const isMCPFirewallConflict = (error) => {
  const status = error?.response?.status ?? error?.statusCode ?? error?.status;
  const code = error?.response?.data?.code ?? error?.code;
  return (
    status === 409 ||
    code === "mcp_firewall_conflict" ||
    code === "active_version_conflict"
  );
};

async function patchMCPFirewall({ gatewayId, patch, expectedVersion }) {
  const body = {
    mcp: patch,
    ...(Number.isInteger(expectedVersion) && expectedVersion > 0
      ? { expected_version: expectedVersion }
      : {}),
  };
  const { data } = await axios.post(
    endpoints.gateway.updateConfig(gatewayId),
    body,
    REQUEST_CONFIG,
  );
  return data?.result ?? { gateway_synced: true };
}

function invalidateFirewallCaches(queryClient) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: [ORG_CONFIG_QUERY_KEY] }),
    queryClient.invalidateQueries({ queryKey: [GATEWAY_CONFIG_QUERY_KEY] }),
    queryClient.invalidateQueries({ queryKey: [ORG_CONFIG_HISTORY_QUERY_KEY] }),
    queryClient.invalidateQueries({ queryKey: ["agentcc-mcp-status"] }),
    queryClient.invalidateQueries({ queryKey: ["agentcc-mcp-tools"] }),
  ]);
}

// Writes MCP Firewall (and combined guardrails + firewall) updates atomically
// via POST update-config with optimistic concurrency (expected_version).
// Always invalidates org-config and gateway-config caches on 200 (including
// gateway_synced:false, since the new version was persisted to the database).
export function useMCPFirewallPatch() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (vars) => patchMCPFirewall(vars),
    onSuccess: () => invalidateFirewallCaches(queryClient),
  });
}
