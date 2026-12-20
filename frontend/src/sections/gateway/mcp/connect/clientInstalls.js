import { mcpEndpoint, SLUG_PATTERN } from "../virtual/virtualServers";

// One table for the console and format-conformance tests. No API accepts a
// key value: clients resolve the environment placeholder on the user's device.
// Public format references are links, not a claim of installed-client proof.
const json = (value) => JSON.stringify(value, null, 2);
export function isPlaceholderGatewayUrl(baseUrl) {
  if (!baseUrl) return false;
  try {
    const parsed = new URL(String(baseUrl).trim());
    return (
      parsed.hostname.toLowerCase().replace(/\.$/, "") === "your_gateway_url"
    );
  } catch {
    return /your_gateway_url/i.test(String(baseUrl));
  }
}

export function clientInstalls(baseUrl, slug, { clientOAuth = true } = {}) {
  if (isPlaceholderGatewayUrl(baseUrl)) {
    throw new Error(
      "The gateway URL is not configured. Set a real gateway address before creating a client install.",
    );
  }
  const base = new URL(baseUrl);
  if (
    !["https:", "http:"].includes(base.protocol) ||
    base.username ||
    base.password ||
    base.search ||
    base.hash ||
    !SLUG_PATTERN.test(slug)
  ) {
    throw new Error(
      "Choose a virtual server with a credential-free HTTP gateway URL.",
    );
  }
  const endpoint = mcpEndpoint(base.href, slug);
  const headers = { Authorization: "Bearer ${env:FUTUREAGI_KEY}" };
  const cursor = { url: endpoint, headers };
  const vscode = { type: "http", url: endpoint, headers };
  const oauthDisabledNote =
    "Client OAuth is disabled on this gateway. Ask an administrator to enable MCP client OAuth (mcp.client_oauth_enabled) on the gateway, or use a scoped API key with Claude Code, Cursor, VS Code, Codex, or Omega CLI.";
  const oauthAvailable = clientOAuth !== false;
  return [
    {
      id: "claude",
      name: "Claude web and Desktop",
      endpoint,
      format: "url",
      requiresClientOAuth: true,
      oauthUnavailable: !oauthAvailable,
      snippet: oauthAvailable ? endpoint : "",
      note: oauthAvailable
        ? "Add a custom connector in Settings > Connectors. Remote connectors use OAuth sign-in, not a pasted gateway key. Requires accepted client sign-in and a publicly reachable gateway."
        : oauthDisabledNote,
      docs: "https://support.claude.com/en/articles/11175166-getting-started-with-custom-connectors-using-remote-mcp",
    },
    {
      id: "claude-code",
      name: "Claude Code",
      endpoint,
      format: "shell",
      snippet: `claude mcp add --transport http futureagi '${endpoint.replaceAll("'", "'\\''")}' --header "Authorization: Bearer $FUTUREAGI_KEY"`,
      note: "Export FUTUREAGI_KEY in your shell first. The CLI may persist the resolved header locally; protect your client configuration.",
      docs: "https://code.claude.com/docs/en/mcp",
    },
    {
      id: "cursor",
      name: "Cursor",
      endpoint,
      format: "json",
      snippet: json({ mcpServers: { futureagi: cursor } }),
      deepLink: `cursor://anysphere.cursor-deeplink/mcp/install?name=futureagi&config=${encodeURIComponent(btoa(JSON.stringify(cursor)))}`,
      note: "Set FUTUREAGI_KEY in the environment available to Cursor. Review the install before confirming.",
      docs: "https://docs.cursor.com/context/model-context-protocol",
    },
    {
      id: "vscode",
      name: "VS Code",
      endpoint,
      format: "json",
      snippet: json({ servers: { futureagi: vscode } }),
      deepLink: `vscode:mcp/install?${encodeURIComponent(JSON.stringify({ name: "futureagi", ...vscode }))}`,
      note: "Save in .vscode/mcp.json. Set FUTUREAGI_KEY in the environment available to VS Code.",
      docs: "https://code.visualstudio.com/docs/copilot/customization/mcp-servers",
    },
    {
      id: "codex",
      name: "Codex",
      endpoint,
      format: "toml",
      snippet: `[mcp_servers.futureagi]\nurl = ${JSON.stringify(endpoint)}\nbearer_token_env_var = "FUTUREAGI_KEY"`,
      note: "Add to ~/.codex/config.toml and export FUTUREAGI_KEY before starting Codex.",
      docs: "https://developers.openai.com/codex/mcp",
    },
    {
      id: "chatgpt",
      name: "ChatGPT",
      endpoint,
      format: "url",
      requiresClientOAuth: true,
      oauthUnavailable: !oauthAvailable,
      snippet: oauthAvailable ? endpoint : "",
      note: oauthAvailable
        ? "Create a custom app in developer mode using this URL. Requires client OAuth sign-in and the appropriate ChatGPT plan; do not put a gateway key in the URL."
        : oauthDisabledNote,
      docs: "https://platform.openai.com/docs/guides/developer-mode",
    },
    {
      id: "responses",
      name: "OpenAI Responses API",
      endpoint,
      format: "json",
      snippet: json({
        tools: [
          {
            type: "mcp",
            server_label: "futureagi",
            server_url: endpoint,
            authorization: "${FUTUREAGI_KEY}",
            require_approval: "always",
          },
        ],
      }),
      note: "This is the tools fragment of a Responses request. Your application must replace the authorization placeholder from its environment; JSON itself does not interpolate variables.",
      docs: "https://platform.openai.com/docs/guides/tools-remote-mcp",
    },
    {
      id: "gemini",
      name: "Gemini CLI",
      endpoint,
      format: "json",
      snippet: json({
        mcpServers: {
          futureagi: {
            httpUrl: endpoint,
            headers: { Authorization: "Bearer ${FUTUREAGI_KEY}" },
          },
        },
      }),
      note: "Add to .gemini/settings.json and export FUTUREAGI_KEY in your shell.",
      docs: "https://geminicli.com/docs/tools/mcp-server/",
    },
    {
      id: "omega",
      name: "Omega CLI & SDK",
      endpoint,
      // Copy the command: Omega CLI does not read an omega.json mcpServers
      // object, and `--url` alone registers an http server.
      format: "shell",
      snippet: `omega mcp add futureagi --url '${endpoint.replaceAll("'", "'\\''")}' --auth-token-env AGENTCC_API_KEY && omega mcp test futureagi`,
      note: "Export AGENTCC_API_KEY in your shell first, then run the command. Omega CLI reads the key from the environment when it connects; the key is not stored in the server entry.",
      docs: null,
    },
    {
      id: "opencode",
      name: "OpenCode",
      endpoint,
      format: "json",
      snippet: json({
        mcp: {
          futureagi: {
            type: "remote",
            url: endpoint,
            headers: { Authorization: "Bearer {env:FUTUREAGI_KEY}" },
          },
        },
      }),
      note: "Add to ~/.config/opencode/opencode.json and export FUTUREAGI_KEY in your shell.",
      docs: "https://opencode.ai/docs/mcp-servers/",
    },
    {
      id: "windsurf",
      name: "Windsurf",
      endpoint,
      format: "json",
      snippet: json({
        mcpServers: {
          futureagi: {
            serverUrl: endpoint,
            headers,
          },
        },
      }),
      note: "Add to ~/.codeium/windsurf/mcp_config.json and set FUTUREAGI_KEY in the environment available to Windsurf.",
      docs: "https://docs.windsurf.com/windsurf/cascade/mcp",
    },
  ];
}
