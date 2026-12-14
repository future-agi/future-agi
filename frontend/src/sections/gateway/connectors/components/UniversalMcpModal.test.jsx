import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import UniversalMcpModal, {
  buildUniversalClientSnippet,
  buildMcpEndpointUrl,
  resolveEffectiveMcpEndpoint,
} from "./UniversalMcpModal";

const OAUTH_METADATA = {
  authorization_endpoint: "https://api.example.com/agentcc/mcp-oauth/authorize",
  token_endpoint: "https://api.example.com/agentcc/mcp-oauth/token",
  registration_endpoint: "https://api.example.com/agentcc/mcp-oauth/register",
};

const CATALOG_MCP_CONFIG = {
  servers: {
    "aws-knowledge-mcp": {
      enabled: true,
      catalog_ref: "aws/aws-knowledge-mcp@1.0.0",
    },
    "cloudflare-docs": {
      enabled: true,
      catalog_ref: "cloudflare/docs@1.0.0",
    },
  },
  virtual_servers: {
    "aws-knowledge-mcp": {
      title: "AWS Knowledge",
      members: ["aws-knowledge-mcp"],
      access: { keys: [], default_for_org: false },
    },
    "docs-direct": {
      title: "Docs Direct",
      members: ["aws-knowledge-mcp", "cloudflare-docs"],
      access: { keys: ["key-bound-1"], default_for_org: false },
    },
  },
};

const CONNECTED_APPS = [
  {
    id: "aws-knowledge-mcp",
    name: "AWS Knowledge",
    serverIds: ["aws-knowledge-mcp"],
    toolCount: 5,
    scope: "workspace",
  },
  {
    id: "cloudflare-docs",
    name: "Cloudflare Docs",
    serverIds: ["cloudflare-docs"],
    toolCount: 2,
    scope: "workspace",
  },
];

const GATEWAY_KEYS = [
  {
    id: "key-unbound-1",
    gatewayKeyId: "key-unbound-1",
    name: "Unbound Key",
    keyPrefix: "sk-unb",
    status: "active",
  },
  {
    id: "key-bound-1",
    gatewayKeyId: "key-bound-1",
    name: "Docs Key",
    keyPrefix: "sk-doc",
    status: "active",
  },
];

describe("Universal MCP helpers", () => {
  it("builds the real gateway /mcp and /mcp/v/<slug> URLs", () => {
    expect(buildMcpEndpointUrl("https://gw.example.com/")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(buildMcpEndpointUrl("https://gw.example.com/v1")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(
      buildMcpEndpointUrl("https://gw.example.com/v1", "docs-direct"),
    ).toBe("https://gw.example.com/mcp/v/docs-direct");
  });

  it("emits OAuth vs bearer snippets per client using AGENTCC_API_KEY", () => {
    const url = "https://gw.example.com/mcp";
    const oauth = buildUniversalClientSnippet({
      clientId: "claude-code",
      mcpUrl: url,
      authMode: "oauth",
    });
    expect(oauth).toContain("claude mcp add --transport http");
    expect(oauth).not.toContain("Authorization");
    const token = buildUniversalClientSnippet({
      clientId: "cursor",
      mcpUrl: url,
      authMode: "token",
    });
    expect(token).toContain("future-agi-mcp");
    expect(token).toContain("Authorization");
    expect(token).toContain("AGENTCC_API_KEY");
  });

  it("resolves /mcp matching MCPDefaultVirtualServer precedence (key binding -> org default -> compat excluding catalog_ref)", () => {
    // 1. Unbound key + no org default: catalog_ref servers are excluded from compat view -> 0 tools
    const unbound = resolveEffectiveMcpEndpoint({
      mcpConfig: CATALOG_MCP_CONFIG,
      selectedKeyId: "key-unbound-1",
      connectedApps: CONNECTED_APPS,
    });
    expect(unbound.mode).toBe("compat");
    expect(unbound.effectiveTools).toBe(0);
    expect(unbound.endpointPath).toBe("/mcp");

    // 2. Key-bound virtual server
    const keyBound = resolveEffectiveMcpEndpoint({
      mcpConfig: CATALOG_MCP_CONFIG,
      selectedKeyId: "key-bound-1",
      connectedApps: CONNECTED_APPS,
    });
    expect(keyBound.mode).toBe("key_bound");
    expect(keyBound.virtualServer.slug).toBe("docs-direct");
    expect(keyBound.effectiveTools).toBe(7);

    // 3. Org-default virtual server for unbound key
    const orgDefaultConfig = {
      ...CATALOG_MCP_CONFIG,
      virtual_servers: {
        ...CATALOG_MCP_CONFIG.virtual_servers,
        "docs-direct": {
          ...CATALOG_MCP_CONFIG.virtual_servers["docs-direct"],
          access: { keys: [], default_for_org: true },
        },
      },
    };
    const orgDefault = resolveEffectiveMcpEndpoint({
      mcpConfig: orgDefaultConfig,
      selectedKeyId: "key-unbound-1",
      connectedApps: CONNECTED_APPS,
    });
    expect(orgDefault.mode).toBe("org_default");
    expect(orgDefault.virtualServer.slug).toBe("docs-direct");
    expect(orgDefault.effectiveTools).toBe(7);

    // 4. Compat view includes enabled non-catalog custom server, excludes catalog_ref
    const mixedConfig = {
      servers: {
        ...CATALOG_MCP_CONFIG.servers,
        "custom-internal": {
          enabled: true,
          tool_count: 3,
        },
        "custom-disabled": {
          enabled: false,
          tool_count: 9,
        },
      },
      virtual_servers: {},
    };
    const compat = resolveEffectiveMcpEndpoint({
      mcpConfig: mixedConfig,
      selectedKeyId: "",
      connectedApps: CONNECTED_APPS,
    });
    expect(compat.mode).toBe("compat");
    expect(compat.effectiveTools).toBe(3);
    expect(compat.effectiveServerCount).toBe(1);
  });
});

describe("UniversalMcpModal", () => {
  it("updates the exposure pill, URL and snippet as options change (legacy fallback without mcpConfig)", () => {
    renderMcp(
      <UniversalMcpModal
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com"
        personalCount={4}
        workspaceCount={3}
        personalTools={80}
        workspaceTools={62}
      />,
    );
    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Effective exposure unknown at /mcp",
    );
    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "https://gw.example.com/mcp",
    );
    expect(screen.getByTestId("universal-mcp-url")).not.toHaveTextContent(
      "/mcp/universal",
    );
    expect(screen.getByTestId("universal-mcp-snippet")).toHaveTextContent(
      "Authorization: Bearer",
    );



    fireEvent.click(screen.getByTestId("universal-mcp-client-vscode"));
    expect(screen.getByTestId("universal-mcp-snippet")).toHaveTextContent(
      ".vscode/mcp.json",
    );
  });

  it("reports 0 effective tools for an unbound key with no org default, separates inventory, and lets the user pick /mcp/v/<slug>", () => {
    const onCreateVirtualServer = vi.fn();
    renderMcp(
      <UniversalMcpModal
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com"
        personalCount={0}
        workspaceCount={2}
        personalTools={0}
        workspaceTools={7}
        mcpConfig={CATALOG_MCP_CONFIG}
        gatewayKeys={GATEWAY_KEYS}
        connectedApps={CONNECTED_APPS}
        onCreateVirtualServer={onCreateVirtualServer}
      />,
    );

    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 0 tools at /mcp",
    );
    expect(screen.getByTestId("universal-mcp-inventory-pill")).toHaveTextContent(
      "Connected inventory: 0 Personal + 2 Workspace apps · 7 tools",
    );
    expect(
      screen.getByTestId("universal-mcp-zero-exposure-notice"),
    ).toBeInTheDocument();

    // Pick named bundle /mcp/v/docs-direct
    fireEvent.click(screen.getByTestId("universal-mcp-pick-vs-docs-direct"));
    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "https://gw.example.com/mcp/v/docs-direct",
    );
    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 7 tools at /mcp/v/docs-direct",
    );
    expect(screen.getByTestId("universal-mcp-snippet")).toHaveTextContent(
      "https://gw.example.com/mcp/v/docs-direct",
    );
    expect(
      screen.queryByTestId("universal-mcp-zero-exposure-notice"),
    ).not.toBeInTheDocument();

    // Reset back to /mcp and click Create virtual server
    fireEvent.click(screen.getByTestId("universal-mcp-reset-endpoint-btn"));
    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "https://gw.example.com/mcp",
    );
    fireEvent.click(screen.getByTestId("universal-mcp-create-vs-btn"));
    expect(onCreateVirtualServer).toHaveBeenCalledTimes(1);
  });

  it("shows key-bound /mcp exposure when a bound gateway key is selected", () => {
    renderMcp(
      <UniversalMcpModal
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com"
        personalCount={0}
        workspaceCount={2}
        personalTools={0}
        workspaceTools={7}
        mcpConfig={CATALOG_MCP_CONFIG}
        gatewayKeys={GATEWAY_KEYS}
        connectedApps={CONNECTED_APPS}
      />,
    );

    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 0 tools at /mcp",
    );

    const keyInput = screen.getByTestId("universal-mcp-key-select");
    fireEvent.change(keyInput, { target: { value: "key-bound-1" } });

    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 7 tools at /mcp via docs-direct (key-bound)",
    );
    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "https://gw.example.com/mcp",
    );
    expect(
      screen.queryByTestId("universal-mcp-zero-exposure-notice"),
    ).not.toBeInTheDocument();
  });

  it("shows org-default /mcp exposure for an unbound key when an org default virtual server is set", () => {
    const orgDefaultConfig = {
      ...CATALOG_MCP_CONFIG,
      virtual_servers: {
        ...CATALOG_MCP_CONFIG.virtual_servers,
        "docs-direct": {
          ...CATALOG_MCP_CONFIG.virtual_servers["docs-direct"],
          access: { keys: [], default_for_org: true },
        },
      },
    };
    renderMcp(
      <UniversalMcpModal
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com"
        personalCount={0}
        workspaceCount={2}
        personalTools={0}
        workspaceTools={7}
        mcpConfig={orgDefaultConfig}
        gatewayKeys={GATEWAY_KEYS}
        connectedApps={CONNECTED_APPS}
      />,
    );

    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 7 tools at /mcp via docs-direct (org default)",
    );
    expect(
      screen.queryByTestId("universal-mcp-zero-exposure-notice"),
    ).not.toBeInTheDocument();
  });

  it("unwraps snippetBaseUrl objects without rendering [object Object]", () => {
    expect(
      buildMcpEndpointUrl(
        { url: "https://gateway.example.com/v1", isPlaceholder: false },
      ),
    ).toBe("https://gateway.example.com/mcp");
    expect(buildMcpEndpointUrl({})).toBe(
      "https://YOUR_GATEWAY_URL/mcp",
    );
  });
});


describe("Universal MCP search-mode, filtered, unknown, and Omega CLI exposure", () => {
  it("reports 3 meta-tools for a search-mode virtual bundle instead of raw member sum", () => {
    const searchConfig = {
      ...CATALOG_MCP_CONFIG,
      virtual_servers: {
        ...CATALOG_MCP_CONFIG.virtual_servers,
        "docs-router": {
          title: "Docs Router",
          mode: "search",
          members: ["aws-knowledge-mcp", "cloudflare-docs"],
          access: { keys: ["key-bound-1"], default_for_org: false },
        },
      },
    };
    const res = resolveEffectiveMcpEndpoint({
      mcpConfig: searchConfig,
      selectedVirtualSlug: "docs-router",
      connectedApps: CONNECTED_APPS,
    });
    expect(res.mode).toBe("virtual_endpoint");
    expect(res.endpointPath).toBe("/mcp/v/docs-router");
    expect(res.effectiveTools).toBe(3);
  });

  it("applies tools.include, tools.exclude, and key access.rules deny for filtered bundles", () => {
    const filteredConfig = {
      servers: {
        github: {
          enabled: true,
          catalog_ref: "github/github@1.0.0",
          tools: ["list_repos", "create_issue", "delete_repo", "secret_admin"],
        },
        linear: {
          enabled: true,
          catalog_ref: "linear/linear@1.0.0",
          tools: ["list_issues", "delete_issue"],
        },
      },
      virtual_servers: {
        "eng-filtered": {
          title: "Eng Filtered",
          mode: "direct",
          members: ["github", "linear"],
          tools: {
            include: ["github/*", "linear/*"],
            exclude: ["github/secret_*"],
          },
          access: {
            keys: ["key-eng"],
            default_for_org: false,
            rules: [
              { match: { key_ids: ["key-eng"] }, deny: ["*/delete_*"] },
            ],
          },
        },
      },
    };
    const res = resolveEffectiveMcpEndpoint({
      mcpConfig: filteredConfig,
      selectedKeyId: "key-eng",
      connectedApps: [],
    });
    expect(res.mode).toBe("key_bound");
    // github: list_repos, create_issue (2); linear: list_issues (1) => 3 total
    expect(res.effectiveTools).toBe(3);
  });

  it("reports unknown exposure instead of inventory count when mcpConfig is null or loading", () => {
    renderMcp(
      <UniversalMcpModal
        open
        onClose={() => {}}
        baseUrl="https://gw.example.com"
        personalCount={0}
        workspaceCount={2}
        personalTools={0}
        workspaceTools={7}
        mcpConfig={null}
        mcpConfigLoading={true}
      />,
    );
    const pill = screen.getByTestId("universal-mcp-exposure-pill");
    expect(pill.textContent).toContain("Loading effective exposure");
    expect(pill.textContent).not.toContain("7 tools");
  });

  it("reports unknown tool count for members with unknown counts without fabricating 12", () => {
    const unknownConfig = {
      servers: {
        custom: { enabled: true, catalog_ref: "acme/custom@1.0.0" },
      },
      virtual_servers: {
        "custom-vs": {
          title: "Custom",
          mode: "direct",
          members: ["custom"],
          access: { keys: [], default_for_org: true },
        },
      },
    };
    const res = resolveEffectiveMcpEndpoint({
      mcpConfig: unknownConfig,
      connectedApps: [{ id: "custom", serverIds: ["custom"], toolCount: null }],
    });
    expect(res.effectiveTools).toBeNull();
  });

  it("emits valid Omega CLI 1.0.1 commands and hides OAuth when clientOAuthEnabled is false", () => {
    const tokenSnippet = buildUniversalClientSnippet({
      clientId: "omega-cli",
      mcpUrl: "https://gw.example.com/mcp/v/docs-direct",
      authMode: "token",
    });
    expect(tokenSnippet).toContain("omega mcp add future-agi-mcp --url");
    expect(tokenSnippet).toContain("--auth-token-env AGENTCC_API_KEY");
    expect(tokenSnippet).toContain("omega mcp test future-agi-mcp");
    expect(tokenSnippet).not.toContain("omega mcp connect");

    const oauthSnippet = buildUniversalClientSnippet({
      clientId: "omega-cli",
      mcpUrl: "https://gw.example.com/mcp/v/docs-direct",
      authMode: "oauth",
      oauth: { metadata: OAUTH_METADATA, clientId: "omega-dcr-1" },
    });
    expect(oauthSnippet).toContain(
      'omega mcp add future-agi-mcp --url "https://gw.example.com/mcp/v/docs-direct"',
    );
    expect(oauthSnippet).toContain(
      `--oauth-authorize "${OAUTH_METADATA.authorization_endpoint}"`,
    );
    expect(oauthSnippet).toContain(
      `--oauth-token "${OAUTH_METADATA.token_endpoint}"`,
    );
    expect(oauthSnippet).toContain('--oauth-client-id "omega-dcr-1"');
    expect(oauthSnippet).toContain("omega mcp login future-agi-mcp\n");
    expect(oauthSnippet).not.toContain("omega mcp login --url");

    renderMcp(
      <UniversalMcpModal
        open
        onClose={() => {}}
        baseUrl="https://gw.example.com"
        mcpConfig={CATALOG_MCP_CONFIG}
        connectedApps={CONNECTED_APPS}
        clientOAuthEnabled={false}
      />,
    );
    expect(screen.queryByTestId("universal-mcp-auth-oauth")).toBeNull();
    expect(screen.getByTestId("universal-mcp-auth-token")).toBeTruthy();
  });

  it("builds the Omega OAuth command from the gateway OAuth metadata and the entered client ID (OME-1889)", () => {
    renderMcp(
      <UniversalMcpModal
        open
        onClose={() => {}}
        baseUrl="https://gw.example.com"
        mcpConfig={CATALOG_MCP_CONFIG}
        connectedApps={CONNECTED_APPS}
        clientOAuthEnabled
        oauthMetadata={OAUTH_METADATA}
      />,
    );
    fireEvent.click(screen.getByTestId("universal-mcp-auth-oauth"));
    fireEvent.click(screen.getByTestId("universal-mcp-client-omega-cli"));
    const snippet = () => screen.getByTestId("universal-mcp-snippet").textContent;
    expect(snippet()).toContain("needs an OAuth client ID");
    expect(snippet()).toContain(OAUTH_METADATA.registration_endpoint);
    expect(snippet()).not.toContain("omega mcp login");

    fireEvent.change(screen.getByTestId("universal-mcp-omega-client-id"), {
      target: { value: "omega-dcr-1" },
    });
    expect(snippet()).toContain('--oauth-client-id "omega-dcr-1"');
    expect(snippet()).toContain("omega mcp login future-agi-mcp");

    fireEvent.change(screen.getByTestId("universal-mcp-omega-client-id"), {
      target: { value: 'x" && rm -rf ~' },
    });
    expect(snippet()).not.toContain("rm -rf");
    expect(snippet()).toContain("needs an OAuth client ID");
  });

  it("says the Omega OAuth metadata is loading while it is being read", () => {
    renderMcp(
      <UniversalMcpModal
        open
        onClose={() => {}}
        baseUrl="https://gw.example.com"
        clientOAuthEnabled
        oauthMetadataLoading
      />,
    );
    fireEvent.click(screen.getByTestId("universal-mcp-auth-oauth"));
    fireEvent.click(screen.getByTestId("universal-mcp-client-omega-cli"));
    const text = screen.getByTestId("universal-mcp-snippet").textContent;
    expect(text).toContain("Loading");
    expect(text).not.toContain("could not be loaded");
  });

  it("shows a metadata note instead of an Omega OAuth command when the OAuth metadata is unavailable", () => {
    renderMcp(
      <UniversalMcpModal
        open
        onClose={() => {}}
        baseUrl="https://gw.example.com"
        clientOAuthEnabled
      />,
    );
    fireEvent.click(screen.getByTestId("universal-mcp-auth-oauth"));
    fireEvent.click(screen.getByTestId("universal-mcp-client-omega-cli"));
    expect(screen.queryByTestId("universal-mcp-omega-client-id")).toBeNull();
    const text = screen.getByTestId("universal-mcp-snippet").textContent;
    expect(text).toContain("could not be loaded");
    expect(text).not.toContain("omega mcp");
  });
});
