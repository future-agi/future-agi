import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// The tools on the reader's own account at a sign-in app (GET
// /agentcc/mcp/connect/{server_id}/tools/). The gateway's organization tool
// list never holds a sign-in app's tools: it lists them only for a caller with
// the person's own account, so the API reads them with that account. Read
// fresh each time the account tools panel opens, so the list after sign-in is the
// new account's.
export const ACCOUNT_TOOLS_QUERY_KEY = "gateway-mcp-account-tools";

export function useAccountTools(serverId, { orgId, viewerId } = {}) {
  return useQuery({
    queryKey: [ACCOUNT_TOOLS_QUERY_KEY, orgId, viewerId, serverId],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(
        endpoints.gateway.mcpConnectionTools(serverId),
        { signal, headers: { "X-Organization-Id": orgId } },
      );
      const tools = data?.result?.tools;
      if (!Array.isArray(tools)) throw new Error("Invalid account tools list");
      return tools;
    },
    enabled: Boolean(orgId && viewerId && serverId),
    retry: false,
    meta: { errorHandled: true },
    staleTime: 0,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

const UNAVAILABLE_REASONS = new Map([
  [
    "not_member",
    "You aren't a member of this organization. Ask an admin for access.",
  ],
  ["connectors_off", "Connectors are off for this organization."],
  ["mcp_off", "Connectors are off for this organization."],
  [
    "server_disabled",
    "An admin has to turn this connector on before you can sign in.",
  ],
  [
    "channel_unavailable",
    "Your organization can't use personal sign-ins on this deployment. Ask an admin to check the gateway setup.",
  ],
  [
    "per_user_channel_off",
    "Your organization can't use personal sign-ins on this deployment. Ask an admin to check the gateway setup.",
  ],
  [
    "server_not_found",
    "Your account's tools aren't available for this connection.",
  ],
  [
    "server_not_per_user",
    "Your account's tools aren't available for this connection.",
  ],
  [
    "sign_in_not_served",
    "Your account's tools aren't available for this connection.",
  ],
]);

const errorCode = (error) => error?.response?.data?.code ?? error?.code;

export const accountToolsUnavailableReason = (error) =>
  UNAVAILABLE_REASONS.get(errorCode(error));

// Typed permission and sign-in refusals are not retried as listing failures.
export function accountToolsFailure(error, { canStart = true } = {}) {
  const code = errorCode(error);
  if (code === "signin_needed") return canStart ? "signin" : "unavailable";
  return accountToolsUnavailableReason(error) ? "unavailable" : "retry";
}
