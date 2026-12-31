import React from "react";
import { describe, expect, it } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";

import ConnectorSnippetPanel, {
  connectorSnippets,
  gatewayMcpUrl,
} from "../ConnectorSnippetPanel";

// A connector drawer's one-click snippets: the gateway's per-app Virtual MCP
// URL (/mcp/v/<slug>) and config, and the gateway's tool catalog API
// (GET /v1/tools) from Python and TypeScript. Copying never sends a request.
describe("the connector snippet panel", () => {
  it("builds the per-app /mcp/v/<slug> URL on the gateway's origin from its /v1 base URL", () => {
    expect(gatewayMcpUrl("https://gw.example.com/v1", "github")).toBe(
      "https://gw.example.com/mcp/v/github",
    );
    expect(gatewayMcpUrl("https://gw.example.com/v1/", "gmail")).toBe(
      "https://gw.example.com/mcp/v/gmail",
    );
    expect(gatewayMcpUrl("https://gw.example.com/v1")).toBe(
      "https://gw.example.com/mcp",
    );
    expect(gatewayMcpUrl(undefined, "github")).toBe(
      "https://YOUR_GATEWAY_URL/mcp/v/github",
    );
  });

  it("gives an app with its own virtual server that server's address", async () => {
    const address = "https://gw.example.com/mcp/v/github";
    expect(gatewayMcpUrl("https://gw.example.com/v1", "github")).toBe(address);
    const user = userEvent.setup();
    render(
      <ConnectorSnippetPanel
        appId="github"
        appName="GitHub"
        baseUrl="https://gw.example.com/v1"
        virtualServer="github"
        placeholder={false}
      />,
    );
    await user.click(
      screen.getByRole("button", { name: "Copy Virtual MCP snippet" }),
    );
    const copied = JSON.parse(await navigator.clipboard.readText());
    expect(copied.mcpServers.github.url).toBe(address);
  });

  it("shows plain /mcp for an app without a virtual server of its own", async () => {
    const address = "https://gw.example.com/mcp";
    const user = userEvent.setup();
    render(
      <ConnectorSnippetPanel
        appId="github"
        appName="GitHub"
        baseUrl="https://gw.example.com/v1"
        virtualServer={null}
        placeholder={false}
      />,
    );
    expect(screen.getByTestId("connector-mcp-url").textContent).toBe(address);
    await user.click(
      screen.getByRole("button", { name: "Copy Virtual MCP snippet" }),
    );
    const copied = JSON.parse(await navigator.clipboard.readText());
    expect(copied.mcpServers["futureagi-gateway"].url).toBe(address);
  });

  it("lists the app's tools from the gateway's /v1/tools and targets /mcp/v/<slug>", () => {
    const snippets = connectorSnippets("github", "https://gw.example.com/v1");
    expect(JSON.parse(snippets.mcp).mcpServers.github).toEqual({
      url: "https://gw.example.com/mcp/v/github",
      headers: { Authorization: "Bearer ${AGENTCC_API_KEY}" },
    });
    expect(snippets.python).toContain('"https://gw.example.com/v1/tools"');
    expect(snippets.python).toContain('params={"connector": "github"}');
    expect(snippets.python).toContain("os.environ['AGENTCC_API_KEY']");
    expect(snippets.typescript).toContain(
      'new URL("https://gw.example.com/v1/tools")',
    );
    expect(snippets.typescript).toContain(
      'url.searchParams.set("connector", "github")',
    );
    expect(snippets.typescript).toContain("process.env.AGENTCC_API_KEY");
  });

  it("copies the per-app Virtual MCP URL in one click", async () => {
    const user = userEvent.setup();
    render(
      <ConnectorSnippetPanel
        appId="github"
        appName="GitHub"
        baseUrl="https://gw.example.com/v1"
        placeholder={false}
      />,
    );
    expect(screen.getByTestId("connector-mcp-url")).toHaveTextContent(
      "https://gw.example.com/mcp/v/github",
    );
    await user.click(
      screen.getByRole("button", { name: "Copy Virtual MCP URL" }),
    );
    expect(await navigator.clipboard.readText()).toBe(
      "https://gw.example.com/mcp/v/github",
    );
    expect(
      screen.queryByText(/Replace YOUR_GATEWAY_URL/),
    ).not.toBeInTheDocument();
  });

  it("supports an explicit virtual server slug when it differs from appId", () => {
    render(
      <ConnectorSnippetPanel
        appId="github"
        appName="GitHub"
        slug="github-prod"
        baseUrl="https://gw.example.com/v1"
        placeholder={false}
      />,
    );
    expect(screen.getByTestId("connector-mcp-url")).toHaveTextContent(
      "https://gw.example.com/mcp/v/github-prod",
    );
  });

  it("copies the chosen snippet: the MCP config, then the Python request", async () => {
    const user = userEvent.setup();
    render(
      <ConnectorSnippetPanel
        appId="github"
        appName="GitHub"
        baseUrl="https://gw.example.com/v1"
        placeholder={false}
      />,
    );
    const snippets = connectorSnippets("github", "https://gw.example.com/v1");
    expect(screen.getByRole("tab", { name: "Virtual MCP" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await user.click(
      screen.getByRole("button", { name: "Copy Virtual MCP snippet" }),
    );
    expect(await navigator.clipboard.readText()).toBe(snippets.mcp);

    await user.click(screen.getByRole("tab", { name: "Python" }));
    expect(screen.getByRole("tab", { name: "Python" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await user.click(screen.getByRole("button", { name: "Copy Python snippet" }));
    expect(await navigator.clipboard.readText()).toBe(snippets.python);
  });

  it("says to replace the placeholder when the gateway's address is not confirmed", () => {
    render(<ConnectorSnippetPanel appId="github" appName="GitHub" />);
    expect(screen.getByTestId("connector-mcp-url")).toHaveTextContent(
      "https://YOUR_GATEWAY_URL/mcp/v/github",
    );
    expect(
      screen.getByText(/Replace YOUR_GATEWAY_URL with your gateway's address/),
    ).toBeInTheDocument();
  });
});
