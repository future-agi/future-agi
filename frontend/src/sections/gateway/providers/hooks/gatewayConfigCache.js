// The organization's saved gateway config in the query cache: its key, and
// the update a connector save makes to it. Kept apart from useGatewayConfig.js,
// whose hooks call the API, so a module that only touches the cache does not
// load them.
export const GATEWAY_CONFIG_QUERY_KEY = "agentcc-gateway-config";

// A connector save (key add, sign-in add, OAuth app save) answers whether
// MCP is on for the organization once it is stored (`mcp_enabled`), and the
// config version it wrote (`version`). When MCP is on, the cached setting
// says so at once, so nothing on the page reads "off" next to the save's
// result while the config is read again (that read goes through the gateway).
// - A read already in flight started before the save, so it is cancelled
//   rather than allowed to land the old setting.
// - A cached config of a later version than the save's (another change read
//   since) is left as it is.
// - Only the switch is known, not the rest of the config (the new server is
//   not in it), so the entry stays stale: a page that mounts on it reads it
//   again. The caller re-reads the config too, which replaces this.
export async function markMCPOnFromSave(queryClient, result) {
  if (result?.mcp_enabled !== true) return;
  const queryKey = [GATEWAY_CONFIG_QUERY_KEY];
  await queryClient.cancelQueries({ queryKey });
  const savedVersion =
    typeof result.version === "number" ? result.version : null;
  queryClient.setQueriesData({ queryKey }, (config) => {
    if (!config || typeof config !== "object") return config;
    if (
      savedVersion !== null &&
      typeof config.version === "number" &&
      config.version > savedVersion
    )
      return config;
    return {
      ...config,
      mcp: {
        ...(config.mcp && typeof config.mcp === "object" ? config.mcp : {}),
        enabled: true,
      },
    };
  });
  await queryClient.invalidateQueries({ queryKey, refetchType: "none" });
}
