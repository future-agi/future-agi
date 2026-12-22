import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// The gateway MCP OAuth server's RFC 8414 metadata (authorize, token and
// registration endpoints). Read only while client OAuth is on and a dialog
// needs it; a failure leaves the dialog on its "metadata unavailable" note.
// Matches ISSUER_PATH in agentcc/mcp_oauth/config.py.
export const ISSUER_PATH = "/agentcc/mcp-oauth";

export function useMCPOAuthServerMetadata({ enabled = true } = {}) {
  return useQuery({
    queryKey: ["agentcc-mcp-oauth-server-metadata"],
    queryFn: async ({ signal }) => {
      const { data } = await axios.get(
        endpoints.gateway.mcpOAuthServerMetadata,
        { signal },
      );
      // Accept only the gateway MCP OAuth server's own document, never the
      // platform MCP server's (a different issuer and client registry).
      const issuer = typeof data?.issuer === "string" ? data.issuer : "";
      return issuer.replace(/\/+$/, "").endsWith(ISSUER_PATH) ? data : null;
    },
    enabled,
    retry: false,
    staleTime: 300000,
    meta: { errorHandled: true },
  });
}
