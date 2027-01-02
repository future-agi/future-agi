import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

import { GATEWAY_CONFIG_QUERY_KEY } from "../../providers/hooks/gatewayConfigCache";

async function patchMCPFirewall(gatewayId, mcpPatch) {
  const { data } = await axios.post(endpoints.gateway.updateConfig(gatewayId), {
    mcp: mcpPatch,
  });
  const result = data?.result;
  if (result?.gateway_synced === false) {
    const warning =
      result?.gateway_warning || "the gateway did not confirm the change.";
    const error = new Error(
      `Saved, but the gateway did not apply it: ${warning}`,
    );
    error.savedButNotApplied = true;
    error.response = result;
    throw error;
  }
  return result;
}

// Writes MCP Firewall v2 subsections (scanning, policy, flow_control, shaping)
// through update-config as an RFC 7386 merge patch. Uses React Query directly
// so legacy tests that partially mock useMCPConfig or useGatewayConfig remain
// unaffected.
export function useMCPFirewallPatch() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ gatewayId, patch }) => patchMCPFirewall(gatewayId, patch),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["agentcc-mcp-status"] });
      queryClient.invalidateQueries({ queryKey: ["agentcc-mcp-tools"] });
      return queryClient.invalidateQueries({
        queryKey: [GATEWAY_CONFIG_QUERY_KEY],
      });
    },
  });
}
