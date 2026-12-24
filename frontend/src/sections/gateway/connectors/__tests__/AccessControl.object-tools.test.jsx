import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp } from "../../mcp/testing/renderMcp";
import AccessControl from "../components/AccessControl";
import { toolSummary, toolsUnlisted } from "../catalog-model";

vi.mock("../../mcp/hooks/useMCPReleaseFeatures", () => ({
  useMCPReleaseFeatures: () => ({ virtualServers: true }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// Real catalog API shape: GET /agentcc/connectors/catalog/ returns provider.tools
// as a metadata object rather than a tool array.
const managedProviderWithObjectTools = {
  id: "tavily-managed",
  account_modes: ["agent"],
  credential: { kind: "managed", mode: "org" },
  connect: { served: true },
  tools: { defaultPosture: "ask", source: "upstream_mcp" },
};

describe("AccessControl and catalog-model with object provider.tools", () => {
  it("renders AccessControl without throwing when provider.tools is a metadata object", () => {
    renderMcp(
      <AccessControl
        appName="Tavily"
        provider={managedProviderWithObjectTools}
      />,
    );

    expect(
      screen.getByText("The catalog does not list tools for this method."),
    ).toBeVisible();
  });

  it("treats object provider.tools as unlisted with zero summarized tools", () => {
    expect(toolsUnlisted(managedProviderWithObjectTools, null)).toBe(true);
    expect(toolSummary(managedProviderWithObjectTools)).toEqual({
      allowed: 0,
      total: 0,
    });
  });
});
