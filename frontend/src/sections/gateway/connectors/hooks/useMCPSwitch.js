import { useQuery } from "@tanstack/react-query";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { mcpSwitch } from "../mcp-turn-on";

export const oauthSwitchReadKey = (orgId) => [
  "gateway-mcp-oauth-switch-check",
  orgId,
];

// A saved-off OAuth setup write is not a new saved-switch read. Until its
// requested re-read settles, don't swap a known off value for injected or
// optimistic cache data. Other flows retain their existing switch handling.
export async function withOAuthSwitchRead(queryClient, orgId, previous, read) {
  if (previous?.state !== "off") return read();
  const key = oauthSwitchReadKey(orgId);
  const token = Symbol();
  queryClient.setQueryData(key, { previous, token });
  try {
    return await read();
  } finally {
    if (queryClient.getQueryData(key)?.token === token)
      queryClient.setQueryData(key, null);
  }
}

// The organization's MCP switch for the connect forms (mcp-turn-on.js
// mcpSwitch), read while `enabled`. The drawer says when the read fails, so
// the app-wide error toast stays off it.
export function useMCPSwitch(
  gatewayId,
  { enabled = true, includeVersion = false } = {},
) {
  const query = useGatewayConfig(gatewayId, {
    enabled: Boolean(gatewayId) && enabled,
    meta: { errorHandled: true },
  });
  const { currentOrganizationId } = useOrganization();
  const { data: oauthRead } = useQuery({
    queryKey: oauthSwitchReadKey(currentOrganizationId),
    enabled: false,
  });
  const state = oauthRead?.previous ?? mcpSwitch(query);
  return includeVersion
    ? {
        ...state,
        version:
          !oauthRead && !query.isError && !query.isFetching && !query.isPending
            ? query.data?.version
            : null,
      }
    : state;
}
