import { describe, it, expect } from "vitest";
import {
  canonicalProductKey,
  groupCatalogVariants,
  summarizeCatalogCounts,
} from "../catalog-model";

describe("connector catalog vendor variant grouping", () => {
  const sampleApps = [
    {
      id: "linear",
      name: "Linear",
      status: "coming_soon",
      providers: [{ id: "linear-rest", auth_type: "oauth2", connect: { served: false } }],
    },
    {
      id: "linear_mcp",
      name: "Linear MCP",
      status: "available",
      providers: [{ id: "linear-mcp", auth_type: "oauth2", connect: { served: true } }],
    },
    {
      id: "slack",
      name: "Slack",
      status: "available",
      providers: [{ id: "slack-oauth", auth_type: "oauth2", connect: { served: true } }],
    },
  ];

  it("maps variant suffixes to one canonical product key", () => {
    expect(canonicalProductKey({ id: "linear_mcp" })).toBe("linear");
    expect(canonicalProductKey({ id: "sentry-mcp" })).toBe("sentry");
    expect(canonicalProductKey({ id: "slack" })).toBe("slack");
  });

  it("groups sibling vendor variants under one app with ready connection methods first", () => {
    const grouped = groupCatalogVariants(sampleApps);
    expect(grouped).toHaveLength(2);
    const linear = grouped.find((g) => g.canonicalId === "linear");
    expect(linear.variantIds).toEqual(["linear", "linear_mcp"]);
    expect(linear.status).toBe("available");
    expect(linear.connectionMethods[0].id).toBe("linear_mcp");
    expect(linear.connectionMethods[0].ready).toBe(true);
  });

  it("reports uniqueApps and connectionMethods alongside existing summary counts", () => {
    const summary = summarizeCatalogCounts(sampleApps);
    expect(summary.total).toBe(3);
    expect(summary.uniqueApps).toBe(2);
    expect(summary.connectionMethods).toBe(3);
  });
});
