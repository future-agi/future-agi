import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import UniversalMcpModal, {
  buildUniversalClientSnippet,
  buildUniversalMcpUrl,
  resolveEffectiveMcpEndpoint,
} from "./UniversalMcpModal";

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
    expect(buildUniversalMcpUrl("https://gw.example.com/", "all")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(buildUniversalMcpUrl("https://gw.example.com/v1", "workspace")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(
      buildUniversalMcpUrl("https://gw.example.com/v1", "all", "docs-direct"),
    ).toBe("https://gw.example.com/mcp/v/docs-direct");
  });

  it("emits OAuth vs bearer snippets per client using AGENTCC_API_KEY", () => {
    const url = "https://gw.example.com/mcp";
    const oauth = buildUniversalClientSnippet({
      clientId: "claude-code",
      mcpUrl: url,
      authMode: "oauth",
      visibility: "all",
    });
    expect(oauth).toContain("claude mcp add --transport http");
    expect(oauth).not.toContain("Authorization");
    const token = buildUniversalClientSnippet({
      clientId: "cursor",
      mcpUrl: url,
      authMode: "token",
      visibility: "workspace",
    });
    expect(token).toContain("future-agi-workspace");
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
      "Exposes 4 Personal + 3 Workspace apps · 142 tools",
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

    fireEvent.click(screen.getByTestId("universal-mcp-scope-workspace"));
    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 3 Workspace apps · 62 tools",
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
      buildUniversalMcpUrl(
        { url: "https://gateway.example.com/v1", isPlaceholder: false },
        "all",
      ),
    ).toBe("https://gateway.example.com/mcp");
    expect(buildUniversalMcpUrl({}, "workspace")).toBe(
      "https://YOUR_GATEWAY_URL/mcp",
    );
  });
});
