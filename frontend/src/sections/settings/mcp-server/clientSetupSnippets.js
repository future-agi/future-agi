// The copyable configurations displayed by ClientSetupGuide. Keep these pure
// so the one-deployment API-base contract covers the actual shipped snippets.
export function buildMcpClientConfigs(mcpUrl) {
  return {
    cursor: JSON.stringify(
      { mcpServers: { futureagi: { url: mcpUrl } } },
      null,
      2,
    ),
    claudeCode: `claude mcp add futureagi --transport http ${mcpUrl}`,
    // Omega CLI 1.0.1: `--transport` needs `--url`; `--url` alone is http.
    omegaCli: `omega mcp add futureagi --url ${mcpUrl}`,
    opencode: JSON.stringify(
      { mcp: { futureagi: { type: "remote", url: mcpUrl } } },
      null,
      2,
    ),
    vscode: JSON.stringify(
      { "mcp.servers": { futureagi: { type: "http", url: mcpUrl } } },
      null,
      2,
    ),
    claudeDesktop: JSON.stringify(
      { mcpServers: { futureagi: { url: mcpUrl } } },
      null,
      2,
    ),
    windsurf: JSON.stringify(
      { mcpServers: { futureagi: { serverUrl: mcpUrl } } },
      null,
      2,
    ),
  };
}
