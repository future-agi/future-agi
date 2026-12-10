import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import {
  CATALOG_PARITY_STATS,
  MCP_REMOTE_CONNECTORS,
  PARITY_APP_TOOLS,
} from "../parity-tools-catalog.generated";
import { routeCatalogTools } from "../tool-router-client";
import ToolRouterDrawer from "./ToolRouterDrawer";

describe("Dynamic BM25-IDF Tool Router & Virtual MCP Bundle Builder", () => {
  it("indexes 2,404 verified connectors (1,532 REST/GraphQL w/ 27,033 tools + 872 dynamic MCP) with >=99.9% token reduction", () => {
    expect(CATALOG_PARITY_STATS.connectorCount).toBe(2404);
    expect(CATALOG_PARITY_STATS.nativeApiConnectorCount).toBe(1532);
    expect(CATALOG_PARITY_STATS.toolCount).toBe(27033);
    expect(Object.keys(PARITY_APP_TOOLS).length).toBe(1532);
    expect(Object.keys(MCP_REMOTE_CONNECTORS).length).toBe(872);
    // Honest mcp-remote servers never have fabricated REST tools
    expect(Object.hasOwn(PARITY_APP_TOOLS, "bannerbear")).toBe(false);
    expect(MCP_REMOTE_CONNECTORS.bannerbear.mcpEndpoint).toBe(
      "https://mcp.bannerbear.com",
    );

    const res = routeCatalogTools("create a GitHub pull request", { topK: 5 });
    expect(res.matches[0].fullName).toBe("github__create_pull_request");
    expect(
      res.matches.some(
        (m) => m.connector === "bannerbear" || m.connector === "baseten",
      ),
    ).toBe(false);
    expect(res.tokenReductionPct).toBeGreaterThanOrEqual(99.9);
  });

  it("renders router matches and switches to Virtual MCP bundle builder", () => {
    const onSelectApp = vi.fn();
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        onSelectApp={onSelectApp}
        baseUrl="https://gw.example.com/v1"
      />,
    );
    expect(screen.getByTestId("tool-router-drawer")).toBeInTheDocument();
    expect(screen.getByTestId("tool-router-metrics")).toHaveTextContent("-99.");
    expect(screen.getByTestId("tool-router-drawer")).not.toHaveTextContent(
      "bannerbear__",
    );

    fireEvent.click(
      screen.getByRole("tab", { name: /Virtual MCP bundle builder/i }),
    );
    expect(screen.getByTestId("virtual-mcp-metrics")).toHaveTextContent("3 /");
    expect(screen.getByTestId("virtual-mcp-config")).toHaveTextContent(
      "streamable-http",
    );
    expect(screen.getByTestId("virtual-mcp-config")).toHaveTextContent(
      "https://gw.example.com/mcp",
    );
    expect(screen.getByTestId("virtual-mcp-config")).not.toHaveTextContent(
      "/mcp/virtual",
    );
    expect(screen.getByTestId("virtual-mcp-config")).toHaveTextContent(
      "Authorization",
    );
  });
});
