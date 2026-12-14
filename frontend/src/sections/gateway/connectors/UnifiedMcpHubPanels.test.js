import { describe, expect, it } from "vitest";
import { mapLegacyMcpSlugToHub } from "./UnifiedMcpHubPanels";

describe("mapLegacyMcpSlugToHub", () => {
  it("maps every legacy MCP and Connectors tab slug to its exact unified hub tab", () => {
    expect(mapLegacyMcpSlugToHub("overview")).toEqual({
      hub: "mcp",
      sub: "overview",
    });
    expect(mapLegacyMcpSlugToHub("connect")).toEqual({
      hub: "mcp",
      sub: "overview",
    });
    expect(mapLegacyMcpSlugToHub("servers")).toEqual({
      hub: "mcp",
      sub: "servers",
    });
    expect(mapLegacyMcpSlugToHub("virtual")).toEqual({
      hub: "mcp",
      sub: "virtual",
    });
    expect(mapLegacyMcpSlugToHub("registry")).toEqual({
      hub: "mcp",
      sub: "registry",
    });
    expect(mapLegacyMcpSlugToHub("resources")).toEqual({
      hub: "mcp",
      sub: "resources",
    });
    expect(mapLegacyMcpSlugToHub("prompts")).toEqual({
      hub: "mcp",
      sub: "resources",
    });
    expect(mapLegacyMcpSlugToHub("playground")).toEqual({
      hub: "try",
      sub: "",
    });
    expect(mapLegacyMcpSlugToHub("guardrails")).toEqual({
      hub: "security",
      sub: "guardrails",
    });
    expect(mapLegacyMcpSlugToHub("approvals")).toEqual({
      hub: "security",
      sub: "approvals",
    });
    expect(mapLegacyMcpSlugToHub("credentials")).toEqual({
      hub: "security",
      sub: "credentials",
    });
    expect(mapLegacyMcpSlugToHub("clients")).toEqual({
      hub: "security",
      sub: "clients",
    });
    expect(mapLegacyMcpSlugToHub("trust")).toEqual({
      hub: "security",
      sub: "trust",
    });
    expect(mapLegacyMcpSlugToHub("calls")).toEqual({ hub: "calls", sub: "" });
    expect(mapLegacyMcpSlugToHub("analytics")).toEqual({
      hub: "calls",
      sub: "analytics",
    });
    expect(mapLegacyMcpSlugToHub("workspace")).toEqual({
      hub: "connectors",
      sub: "workspace",
    });
  });
});
