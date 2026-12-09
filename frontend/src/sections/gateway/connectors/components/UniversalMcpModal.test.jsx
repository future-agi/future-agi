import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import UniversalMcpModal, {
  buildUniversalClientSnippet,
  buildUniversalMcpUrl,
} from "./UniversalMcpModal";

describe("Universal MCP helpers", () => {
  it("builds the scoped universal URL", () => {
    expect(buildUniversalMcpUrl("https://gw.example.com/", "all")).toBe(
      "https://gw.example.com/mcp/universal?scope=all",
    );
    expect(buildUniversalMcpUrl("https://gw.example.com", "workspace")).toBe(
      "https://gw.example.com/mcp/universal?scope=workspace",
    );
  });

  it("emits OAuth vs bearer snippets per client", () => {
    const url = "https://gw.example.com/mcp/universal?scope=all";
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
      "https://gw.example.com/mcp/universal?scope=all",
    );

    fireEvent.click(screen.getByTestId("universal-mcp-scope-workspace"));
    expect(screen.getByTestId("universal-mcp-exposure-pill")).toHaveTextContent(
      "Exposes 3 Workspace apps · 62 tools",
    );
    expect(screen.getByTestId("universal-mcp-url")).toHaveTextContent(
      "?scope=workspace",
    );

    fireEvent.click(screen.getByTestId("universal-mcp-auth-token"));
    expect(screen.getByTestId("universal-mcp-snippet")).toHaveTextContent(
      "Authorization: Bearer",
    );

    fireEvent.click(screen.getByTestId("universal-mcp-client-vscode"));
    expect(screen.getByTestId("universal-mcp-snippet")).toHaveTextContent(
      ".vscode/mcp.json",
    );
  });

  it("unwraps snippetBaseUrl objects without rendering [object Object]", () => {
    expect(
      buildUniversalMcpUrl(
        { url: "https://gateway.futureagi.com/", isPlaceholder: false },
        "all",
      ),
    ).toBe("https://gateway.futureagi.com/mcp/universal?scope=all");
    expect(buildUniversalMcpUrl({}, "workspace")).toBe(
      "https://gateway.futureagi.com/mcp/universal?scope=workspace",
    );
  });
});
