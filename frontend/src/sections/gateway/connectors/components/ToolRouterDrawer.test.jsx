import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import {
  CATALOG_PARITY_STATS,
  MCP_REMOTE_CONNECTORS,
  PARITY_APP_TOOLS,
} from "../parity-tools-catalog.generated";
import { getToolRouterStats, routeCatalogTools } from "../tool-router-client";
import ToolRouterDrawer from "./ToolRouterDrawer";

describe("Dynamic BM25-IDF Tool Router & Virtual MCP Bundle Builder", () => {
  it("computes honest dynamic catalog stats without verified claims and filters unreachable/placeholder hosts", () => {
    expect(CATALOG_PARITY_STATS.listedConnectorCount).toBe(2404);
    expect(CATALOG_PARITY_STATS.catalogProviderCount).toBe(2469);
    expect(CATALOG_PARITY_STATS.verifiedConnectorCount).toBe(0);
    expect(CATALOG_PARITY_STATS.catalogInlineToolCount).toBe(25480);
    expect(CATALOG_PARITY_STATS.toolCount).toBe(25480);
    expect(Object.keys(PARITY_APP_TOOLS).length).toBe(1532);
    expect(Object.keys(MCP_REMOTE_CONNECTORS).length).toBe(872);

    const stats = getToolRouterStats();
    expect(stats.verifiedConnectorCount).toBe(0);
    expect(stats.catalogInlineToolCount).toBe(25480);
    expect(stats.excludedConnectorCount).toBeGreaterThan(450);
    expect(stats.connectorCount + stats.excludedConnectorCount).toBe(
      stats.catalogListedConnectorCount,
    );
    expect(stats.toolCount).toBeGreaterThan(20000);
    expect(stats.toolCount).toBeLessThan(27033);

    // Honest mcp-remote servers never have fabricated REST tools
    expect(Object.hasOwn(PARITY_APP_TOOLS, "bannerbear")).toBe(false);
    expect(MCP_REMOTE_CONNECTORS.bannerbear.mcpEndpoint).toBe(
      "https://mcp.bannerbear.com",
    );

    const res = routeCatalogTools("create a GitHub pull request", { topK: 5 });
    expect(res.matches[0].fullName).toBe("github__create_pull_request");
    expect(res.verifiedConnectorCount).toBe(0);
    expect(res.toolCount).toBe(stats.toolCount);
    expect(
      res.matches.some(
        (m) => m.connector === "bannerbear" || m.connector === "baseten",
      ),
    ).toBe(false);
    expect(res.tokenReductionPct).toBeGreaterThanOrEqual(99.9);

    // Dead/placeholder hosts are excluded from routing results
    for (const [query, blocked] of [
      ["marketo leads programs", "marketo"],
      ["clarifai inference", "clarifai"],
      ["akeneo products", "akeneo"],
      ["list okta audit logs", "okta"],
      ["search jira issues", "jira"],
    ]) {
      const blockedRes = routeCatalogTools(query, { topK: 10 });
      expect(blockedRes.matches.some((m) => m.connector === blocked)).toBe(false);
    }
  });

  it("renders honest dynamic copy without 'verified' for listed entries and switches to Virtual MCP bundle builder", () => {
    const onSelectApp = vi.fn();
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        onSelectApp={onSelectApp}
        baseUrl="https://gw.example.com/v1"
      />,
    );
    const drawer = screen.getByTestId("tool-router-drawer");
    expect(drawer).toBeInTheDocument();
    expect(drawer).not.toHaveTextContent(/verified REST\/GraphQL connectors/i);
    expect(drawer).not.toHaveTextContent(/27,033/);
    expect(drawer).toHaveTextContent(/catalog-listed/i);
    expect(drawer).toHaveTextContent(/unreviewed unless marked Verified/i);
    expect(screen.getByTestId("tool-router-metrics")).toHaveTextContent("Est. context saved");
    expect(screen.getByTestId("tool-router-metrics")).toHaveTextContent("~99.");
    expect(drawer).not.toHaveTextContent("bannerbear__");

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

  it("uses live served catalog counts when apps are provided and only mentions verified when verified > 0", () => {
    const liveApps = [
      {
        id: "github",
        name: "GitHub",
        default_provider: "remote",
        providers: [{ id: "remote", tier: "listed", tools: [{ name: "a" }] }],
      },
      {
        id: "stripe",
        name: "Stripe",
        default_provider: "remote",
        providers: [{ id: "remote", tier: "verified", tools: [{ name: "b" }] }],
      },
      {
        id: "dead-app",
        name: "Dead App",
        status: "coming_soon",
        providers: [],
      },
    ];
    renderMcp(
      <ToolRouterDrawer
        open
        onClose={vi.fn()}
        baseUrl="https://gw.example.com/v1"
        apps={liveApps}
      />,
    );
    const drawer = screen.getByTestId("tool-router-drawer");
    expect(drawer).toHaveTextContent(
      /2 connectable connectors \(1 verified, 3 catalog-listed/i,
    );
  });
});
