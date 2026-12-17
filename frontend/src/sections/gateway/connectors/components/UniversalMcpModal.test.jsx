import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import UniversalMcpModal, {
  buildUniversalClientSnippet,
  buildUniversalMcpUrl,
} from "./UniversalMcpModal";

describe("Universal MCP helpers", () => {
  it("builds the real gateway /mcp URL", () => {
    expect(buildUniversalMcpUrl("https://gw.example.com/", "all")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(buildUniversalMcpUrl("https://gw.example.com/v1", "workspace")).toBe(
      "https://gw.example.com/mcp",
    );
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

  it("omits inputs and bearer_token_env_var in OAuth mode for VS Code and Codex", () => {
    const url = "https://gw.example.com/mcp";
    const vscodeOauth = buildUniversalClientSnippet({
      clientId: "vscode",
      mcpUrl: url,
      authMode: "oauth",
      visibility: "all",
    });
    const parsed = JSON.parse(vscodeOauth.replace(/^\/\/[^\n]*\n/, ""));
    expect(parsed.inputs).toBeUndefined();
    expect(parsed.servers["future-agi-mcp"]).toEqual({
      type: "http",
      url,
    });

    const codexOauth = buildUniversalClientSnippet({
      clientId: "codex",
      mcpUrl: url,
      authMode: "oauth",
      visibility: "all",
    });
    expect(codexOauth).toContain("[mcp_servers.future-agi-mcp]");
    expect(codexOauth).not.toContain("bearer_token_env_var");
  });
});

describe("UniversalMcpModal", () => {
  it("updates the exposure pill, URL and snippet as options change", () => {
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
    const vscodeSnippet = screen.getByTestId("universal-mcp-snippet").textContent;
    const parsedVscode = JSON.parse(vscodeSnippet.replace(/^\/\/[^\n]*\n/, ""));
    expect(parsedVscode.inputs).toEqual([
      expect.objectContaining({
        id: "agentccApiKey",
        type: "promptString",
        password: true,
      }),
    ]);
    expect(
      parsedVscode.servers["future-agi-workspace"].headers.Authorization,
    ).toBe("Bearer ${input:agentccApiKey}");

    fireEvent.click(screen.getByTestId("universal-mcp-client-codex"));
    const codexSnippet = screen.getByTestId("universal-mcp-snippet").textContent;
    expect(codexSnippet).toContain("~/.codex/config.toml");
    expect(codexSnippet).toContain("[mcp_servers.future-agi-workspace]");
    expect(codexSnippet).toContain('bearer_token_env_var = "AGENTCC_API_KEY"');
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
