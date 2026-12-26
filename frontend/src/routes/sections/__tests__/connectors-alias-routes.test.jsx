import { describe, expect, it } from "vitest";
import { dashboardRoutes } from "../dashboard";

describe("Top-level /dashboard/connectors and /dashboard/mcp aliases", () => {
  it("registers connectors and mcp child aliases under /dashboard", () => {
    const [dashboard] = dashboardRoutes(null, null, { isCloud: true });
    const paths = (dashboard?.children || []).map((c) => c.path);
    expect(paths).toContain("connectors");
    expect(paths).toContain("mcp");
  });
});
