import { describe, expect, it } from "vitest";
import { dashboardRoutes } from "src/routes/sections/dashboard";
import { apiErrorPageTemplate } from "../apiErrorEvent";

// The app's own route declarations, with the top-level entries the router in
// routes/sections/index.jsx adds around them.
const routes = [
  { path: "/" },
  { path: "/sos" },
  { path: "/mcp/authorize" },
  ...dashboardRoutes(null, null, { isCloud: true }),
  { path: "/shared/:token" },
  { path: "*" },
];

const UUID = "7b0d3c2e-5f1a-4c8e-9d2b-3a4f5e6d7c8b";
const HEX = "a3f9c27e41b08d5f6e2a9c4b7d1e0f38";

describe("api_error page template from the app's routes", () => {
  it.each([
    // An ID that is also a route word elsewhere is still an ID here.
    ["/dashboard/users/admin", "/dashboard/users/{id}"],
    ["/dashboard/users/developer", "/dashboard/users/{id}"],
    ["/dashboard/users/billing", "/dashboard/users/{id}"],
    [`/dashboard/users/${UUID}`, "/dashboard/users/{id}"],
    ["/dashboard/users/12345", "/dashboard/users/{id}"],
    // The trailing literal decides which route matched.
    ["/dashboard/skills/reviews", "/dashboard/skills/reviews"],
    ["/dashboard/skills/reviews/edit", "/dashboard/skills/{id}/edit"],
    ["/dashboard/skills/archived/edit", "/dashboard/skills/{id}/edit"],
    // Distinct Observe tabs keep their names.
    [`/dashboard/observe/${HEX}/llm-tracing`, "/dashboard/observe/{id}/llm-tracing"],
    ["/dashboard/observe/42/query", "/dashboard/observe/{id}/query"],
    ["/dashboard/observe/42/sessions", "/dashboard/observe/{id}/sessions"],
    [`/shared/${HEX}`, "/shared/{id}"],
    ["/mcp/authorize", "/mcp/authorize"],
    [`/no-such-page/${UUID}`, "/{id}"],
  ])("reports %s as %s", (pathname, page) => {
    expect(apiErrorPageTemplate(routes, pathname)).toBe(page);
  });

  it("reports unmatched without a route tree", () => {
    expect(apiErrorPageTemplate(undefined, "/dashboard/users/admin")).toBe(
      "unmatched",
    );
  });
});
