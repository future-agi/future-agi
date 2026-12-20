import { describe, it, expect } from "vitest";
import {
  canonicalProductKey,
  groupCatalogVariants,
  summarizeCatalogCounts,
  summarizeCatalogVariantCounts,
} from "../catalog-model";

describe("connector catalog vendor variant grouping", () => {
  const sampleApps = [
    {
      id: "linear",
      name: "Linear",
      status: "coming_soon",
      providers: [
        {
          id: "linear-rest",
          auth_type: "oauth2",
          connect: { served: false },
        },
      ],
    },
    {
      id: "linear_mcp",
      name: "Linear MCP",
      status: "available",
      providers: [
        {
          id: "linear-mcp",
          auth_type: "oauth2",
          connect: { served: true },
        },
      ],
    },
    {
      id: "slack",
      name: "Slack",
      status: "available",
      providers: [
        {
          id: "slack-oauth",
          auth_type: "oauth2",
          connect: { served: true },
        },
      ],
    },
  ];

  it("maps variant suffixes to one canonical product key without collapsing distinct apps", () => {
    expect(canonicalProductKey({ id: "linear_mcp" })).toBe("linear");
    expect(canonicalProductKey({ id: "sentry-mcp" })).toBe("sentry");
    expect(canonicalProductKey({ id: "grafana-local" })).toBe("grafana");
    expect(canonicalProductKey({ id: "grafana-remote-mcp" })).toBe("grafana");
    expect(canonicalProductKey({ id: "grafana-loki" })).toBe("grafana-loki");
    expect(canonicalProductKey({ id: "slack" })).toBe("slack");
  });

  it("groups sibling vendor variants under one app with ready connection methods first and runtime explanations", () => {
    const grouped = groupCatalogVariants(sampleApps);
    expect(grouped).toHaveLength(2);
    const linear = grouped.find((g) => g.canonicalId === "linear");
    expect(linear.variantIds).toEqual(["linear", "linear_mcp"]);
    expect(linear.status).toBe("available");
    expect(linear.connectionMethods[0].id).toBe("linear_mcp");
    expect(linear.connectionMethods[0].ready).toBe(true);
    expect(linear.connectionMethods[1].id).toBe("linear");
    expect(linear.connectionMethods[1].ready).toBe(false);
    expect(linear.connectionMethods[0].runtime).toBeTruthy();
    expect(linear.connectionMethods[1].runtime).toBeTruthy();
  });

  it("groups Grafana local and cloud variants from the same vendor ready-first", () => {
    const grafanaPair = [
      {
        id: "grafana-local",
        name: "Grafana Local",
        vendor: { name: "Grafana Labs", domains: ["grafana.com"] },
        status: "coming_soon",
        local_only: true,
        auth_kind: null,
        providers: [],
      },
      {
        id: "grafana-cloud",
        name: "Grafana Cloud",
        vendor: { name: "Grafana Labs", domains: ["grafana.com"] },
        status: "available",
        providers: [
          {
            id: "grafana-hosted-mcp",
            kind: "vendor_mcp",
            credential: { kind: "oauth2", mode: "per_user" },
            connect: { served: true },
          },
        ],
      },
      {
        id: "grafana-loki",
        name: "Grafana Loki",
        vendor: { name: "Grafana Labs", domains: ["grafana.com"] },
        status: "available",
        providers: [
          {
            id: "loki-key",
            credential: { kind: "api_key", mode: "shared", header_name: "Authorization" },
          },
        ],
      },
    ];

    const grouped = groupCatalogVariants(grafanaPair);
    expect(grouped).toHaveLength(2);
    const grafana = grouped.find((g) => g.canonicalId === "grafana");
    expect(grafana.name).toBe("Grafana Cloud");
    expect(grafana.status).toBe("available");
    expect(grafana.variantIds).toEqual(["grafana-local", "grafana-cloud"]);
    expect(grafana.connectionMethods.map((m) => m.id)).toEqual([
      "grafana-cloud",
      "grafana-local",
    ]);
    expect(grafana.connectionMethods[0].ready).toBe(true);
    expect(grafana.connectionMethods[0].runtime).toContain("Hosted MCP");
    expect(grafana.connectionMethods[1].ready).toBe(false);
    expect(grafana.connectionMethods[1].runtime).toMatch(/local setup/i);
  });

  it("reports uniqueApps, connectionMethods, and readyConnectionMethods consistently before and after grouping", () => {
    const rawSummary = summarizeCatalogVariantCounts(sampleApps);
    expect(rawSummary.total).toBe(3);
    expect(rawSummary.uniqueApps).toBe(2);
    expect(rawSummary.connectionMethods).toBe(3);
    expect(rawSummary.readyConnectionMethods).toBe(2);

    const grouped = groupCatalogVariants(sampleApps);
    const groupedSummary = summarizeCatalogVariantCounts(grouped);
    expect(groupedSummary.uniqueApps).toBe(2);
    expect(groupedSummary.connectionMethods).toBe(3);
    expect(groupedSummary.readyConnectionMethods).toBe(2);
  });

  it("reports uniqueApps and connectionMethods alongside existing summarizeCatalogCounts", () => {
    const summary = summarizeCatalogCounts(sampleApps);
    expect(summary.total).toBe(3);
    expect(summary.uniqueApps).toBe(2);
    expect(summary.connectionMethods).toBe(3);
  });
});
