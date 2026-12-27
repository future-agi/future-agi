import { describe, expect, it, vi } from "vitest";
import {
  buildVirtualMcpBundlePlan,
  getToolRouterStats,
} from "../tool-router-client";

describe("buildVirtualMcpBundlePlan", () => {
  it("never labels runtime-discovered MCP connector bundles as 0 schemas or ~100% savings", () => {
    const plan = buildVirtualMcpBundlePlan({
      bundleName: "docs-pair",
      connectors: ["aws-knowledge-mcp-server", "context7"],
      mode: "direct",
      allowDynamicConnectors: true,
      fullCatalogTokens: 20000,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(plan.hasDynamicTools).toBe(true);
    expect(plan.exposedToolsKnown).toBe(false);
    expect(plan.directToolsLabel).toBe("Direct tools (discovered at runtime)");
    expect(plan.directToolsLabel).not.toContain("0 schemas");
    expect(plan.exposedToolsLabel).toBe("Discovered at runtime");
    expect(plan.tokenSavingsKnown).toBe(false);
    expect(plan.exposedTokens).toBeNull();
    expect(plan.tokenSavingsPct).toBeNull();
    expect(plan.tokenSavingsLabel).toBe("Unknown until discovery");
  });

  it("uses live discovered tool inventories consistently for exposed count and context savings", () => {
    const plan = buildVirtualMcpBundlePlan({
      bundleName: "docs-pair",
      connectors: ["aws-knowledge-mcp-server", "context7"],
      mode: "direct",
      allowDynamicConnectors: true,
      connectorToolCounts: {
        "aws-knowledge-mcp-server": 5,
        context7: 2,
      },
      fullCatalogTokens: 20000,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(plan.hasDynamicTools).toBe(false);
    expect(plan.totalTools).toBe(7);
    expect(plan.exposedTools).toBe(7);
    expect(plan.exposedToolsKnown).toBe(true);
    expect(plan.directToolsLabel).toBe("Direct tools (7 schemas)");
    expect(plan.exposedToolsLabel).toBe("7 schemas");
    expect(plan.tokenSavingsKnown).toBe(true);
    expect(plan.exposedTokens).toBe(7 * 148);
    const expectedSavings = Number(((1 - (7 * 148) / 20000) * 100).toFixed(2));
    expect(plan.tokenSavingsPct).toBe(expectedSavings);
    expect(plan.tokenSavingsLabel).toBe(`${expectedSavings}%`);
  });

  it("exposes 3 router meta-tools with consistent savings over live discovered MCP tools", () => {
    const plan = buildVirtualMcpBundlePlan({
      bundleName: "docs-pair",
      connectors: ["aws-knowledge-mcp-server", "context7"],
      mode: "router",
      allowDynamicConnectors: true,
      connectorToolCounts: {
        "aws-knowledge-mcp-server": 5,
        context7: 2,
      },
      baseUrl: "https://gw.example.com/v1",
    });

    expect(plan.exposedTools).toBe(3);
    expect(plan.exposedToolsKnown).toBe(true);
    expect(plan.exposedToolsLabel).toBe("3 router meta-tools");
    expect(plan.tokenSavingsKnown).toBe(true);
    expect(plan.exposedTokens).toBe(420);
    // With no override the baseline is the whole indexed tool catalog, and
    // never less than the bundle's own live-discovered tools.
    const baseline = Math.max(getToolRouterStats().toolCount * 148, 7 * 148);
    expect(plan.fullCatalogTokens).toBe(baseline);
    expect(plan.fullCatalogTokens).toBeGreaterThanOrEqual(7 * 148);
    const expectedSavings = Number(((1 - 420 / baseline) * 100).toFixed(2));
    expect(plan.tokenSavingsPct).toBe(expectedSavings);
    expect(plan.tokenSavingsLabel).toBe(`${expectedSavings}%`);
  });

  it("targets scoped /mcp/v/<slug> endpoint and preserves chosen connectors and write approval", () => {
    const plan = buildVirtualMcpBundlePlan({
      bundleName: "Support Bundle",
      connectors: ["github", "linear"],
      mode: "direct",
      requireApprovalForWrite: true,
      baseUrl: "https://gw.example.com/v1",
      savedSlug: "support-bundle",
      savedEndpointPath: "/mcp/v/support-bundle",
    });

    expect(plan.endpoint).toBe("https://gw.example.com/mcp/v/support-bundle");
    const parsed = JSON.parse(plan.mcpConfigJson);
    expect(parsed.mcpServers["support-bundle"].url).toBe(
      "https://gw.example.com/mcp/v/support-bundle",
    );
    expect(plan.enforced).toBe(true);
    expect(plan.writeApprovalEnforced).toBe(true);
    expect(plan.enforcementNotice).toBeNull();
    expect(plan.savePayload).toEqual({
      slug: "support-bundle",
      name: "Support Bundle",
      connectors: ["github", "linear"],
      mode: "direct",
      require_approval_for_write: true,
      approval_policy: { mode: "writes" },
    });
  });

  it("binds Copy config to backend-returned slug and endpoint when returned slug differs from requested", () => {
    const plan = buildVirtualMcpBundlePlan({
      bundleName: "Ops Bundle",
      connectors: ["google-sheets", "google-drive"],
      mode: "router",
      requireApprovalForWrite: true,
      baseUrl: "https://gw.example.com/v1",
      savedSlug: "ops-bundle-srv",
      savedEndpointPath: "/mcp/v/ops-bundle-srv",
    });

    expect(plan.saved).toBe(true);
    expect(plan.slug).toBe("ops-bundle-srv");
    expect(plan.endpoint).toBe("https://gw.example.com/mcp/v/ops-bundle-srv");
    const parsed = JSON.parse(plan.mcpConfigJson);
    expect(Object.keys(parsed.mcpServers)).toEqual(["ops-bundle-srv"]);
    expect(parsed.mcpServers["ops-bundle-srv"].url).toBe(
      "https://gw.example.com/mcp/v/ops-bundle-srv",
    );
  });

  it("resolves fallback origin via gatewayEndpoint rules (loopback, derived port, hosted placeholder)", () => {
    const loopbackPlan = buildVirtualMcpBundlePlan({
      bundleName: "Local Bundle",
      connectors: ["github"],
      baseUrl: "http://localhost:8090/v1",
      hosted: false,
      deploymentModeConfirmed: true,
    });
    expect(loopbackPlan.endpoint).toBe(
      "http://localhost:8090/mcp/v/local-bundle",
    );

    const hostedPlaceholderPlan = buildVirtualMcpBundlePlan({
      bundleName: "Hosted Missing",
      connectors: ["github"],
      baseUrl: "http://localhost:8090/v1",
      hosted: true,
      deploymentModeConfirmed: true,
    });
    expect(hostedPlaceholderPlan.endpoint).toBe(
      "https://YOUR_GATEWAY_URL/mcp/v/hosted-missing",
    );

    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    try {
      const derivedPlan = buildVirtualMcpBundlePlan({
        bundleName: "Derived Bundle",
        connectors: ["github"],
        baseUrl: "http://localhost:8090/v1",
        hosted: false,
        deploymentModeConfirmed: true,
      });
      expect(derivedPlan.endpoint).toMatch(
        /^https?:\/\/[^/]+:28090\/mcp\/v\/derived-bundle$/,
      );
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("marks policies as preview-only when virtual_servers is disabled", () => {
    const plan = buildVirtualMcpBundlePlan({
      bundleName: "Support Bundle",
      connectors: ["github"],
      mode: "direct",
      requireApprovalForWrite: true,
      virtualServersEnabled: false,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(plan.enforced).toBe(false);
    expect(plan.writeApprovalEnforced).toBe(false);
    expect(plan.enforcementNotice).toMatch(/preview-only/i);
    expect(plan.enforcementNotice).toMatch(/virtual_servers/i);
  });

  it("returns null tokenSavingsPct and Unknown until discovery for empty or dynamic-unknown bundles", () => {
    const dynamicPlan = buildVirtualMcpBundlePlan({
      bundleName: "docs-pair",
      connectors: ["aws-knowledge-mcp-server", "context7"],
      mode: "direct",
      allowDynamicConnectors: true,
      fullCatalogTokens: 20000,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(dynamicPlan.tokenSavingsKnown).toBe(false);
    expect(dynamicPlan.exposedTokens).toBeNull();
    expect(dynamicPlan.tokenSavingsPct).toBeNull();
    expect(dynamicPlan.tokenSavingsLabel).toBe("Unknown until discovery");
    expect(dynamicPlan.directToolsLabel).not.toContain("0 schemas");

    const emptyPlan = buildVirtualMcpBundlePlan({
      bundleName: "empty-bundle",
      connectors: [],
      mode: "direct",
      fullCatalogTokens: 20000,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(emptyPlan.tokenSavingsKnown).toBe(false);
    expect(emptyPlan.exposedTokens).toBeNull();
    expect(emptyPlan.tokenSavingsPct).toBeNull();
    expect(emptyPlan.tokenSavingsLabel).toBe("Unknown until discovery");
    expect(emptyPlan.directToolsLabel).not.toContain("0 schemas");
  });

  it("computes consistent tokenSavingsPct and tokenSavingsLabel for 5+2 and router inventories", () => {
    const directPlan = buildVirtualMcpBundlePlan({
      bundleName: "docs-pair",
      connectors: ["aws-knowledge-mcp-server", "context7"],
      mode: "direct",
      allowDynamicConnectors: true,
      connectorToolCounts: {
        "aws-knowledge-mcp-server": 5,
        context7: 2,
      },
      fullCatalogTokens: 20000,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(directPlan.directToolsLabel).toBe("Direct tools (7 schemas)");
    expect(directPlan.exposedTools).toBe(7);
    expect(directPlan.totalTools).toBe(7);
    expect(directPlan.tokenSavingsKnown).toBe(true);
    expect(directPlan.exposedTokens).toBe(7 * 148);
    const expectedDirectSavings = Number(
      ((1 - (7 * 148) / 20000) * 100).toFixed(2),
    );
    expect(directPlan.tokenSavingsPct).toBe(expectedDirectSavings);
    expect(directPlan.tokenSavingsLabel).toBe(`${expectedDirectSavings}%`);

    const routerPlan = buildVirtualMcpBundlePlan({
      bundleName: "docs-pair",
      connectors: ["aws-knowledge-mcp-server", "context7"],
      mode: "router",
      allowDynamicConnectors: true,
      connectorToolCounts: {
        "aws-knowledge-mcp-server": 5,
        context7: 2,
      },
      fullCatalogTokens: 20000,
      baseUrl: "https://gw.example.com/v1",
    });

    expect(routerPlan.exposedTools).toBe(3);
    expect(routerPlan.exposedToolsLabel).toBe("3 router meta-tools");
    expect(routerPlan.tokenSavingsKnown).toBe(true);
    expect(routerPlan.exposedTokens).toBe(420);
    const expectedRouterSavings = Number(((1 - 420 / 20000) * 100).toFixed(2));
    expect(routerPlan.tokenSavingsPct).toBe(expectedRouterSavings);
    expect(routerPlan.tokenSavingsLabel).toBe(`${expectedRouterSavings}%`);
  });
});
