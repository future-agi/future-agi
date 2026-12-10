import React from "react";
import { describe, expect, it } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { render, screen } from "@testing-library/react";

import { dashboardRoutes } from "../dashboard";

function LocationEcho() {
  const location = useLocation();
  return <div data-testid="resolved-path">{location.pathname}</div>;
}

describe("friendly dashboard route aliases (BUG-05)", () => {
  const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: true });
  const children = dashboardRoute.children || [];
  const developRoute = children.find((r) => r.path === "develop");

  const findTopAlias = (path) => children.find((r) => r.path === path);
  const findDevelopChild = (path) =>
    (developRoute?.children || []).find((r) => r.path === path);

  it.each([
    ["/dashboard/datasets", "datasets", "/dashboard/develop"],
    ["/dashboard/experiments", "experiments", "/dashboard/evaluations"],
    ["/dashboard/prompts", "prompts", "/dashboard/workbench/all"],
  ])(
    "redirects %s cleanly to %s with replace",
    (fromPath, routeKey, expectedTarget) => {
      const alias = findTopAlias(routeKey);
      expect(alias).toBeDefined();

      render(
        <MemoryRouter initialEntries={[fromPath]}>
          <Routes>
            <Route path="/dashboard">
              <Route path={routeKey} element={alias.element} />
              <Route path="*" element={<LocationEcho />} />
            </Route>
          </Routes>
        </MemoryRouter>,
      );

      expect(screen.getByTestId("resolved-path")).toHaveTextContent(
        expectedTarget,
      );
    },
  );

  it("declares /dashboard/develop/experiments before :dataset so it redirects instead of 404ing", () => {
    const devChildren = developRoute?.children || [];
    const expIndex = devChildren.findIndex((r) => r.path === "experiments");
    const datasetIndex = devChildren.findIndex((r) => r.path === ":dataset");
    expect(expIndex).toBeGreaterThanOrEqual(0);
    expect(datasetIndex).toBeGreaterThan(expIndex);

    const alias = findDevelopChild("experiments");
    render(
      <MemoryRouter initialEntries={["/dashboard/develop/experiments"]}>
        <Routes>
          <Route path="/dashboard/develop/experiments" element={alias.element} />
          <Route path="*" element={<LocationEcho />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.getByTestId("resolved-path")).toHaveTextContent(
      "/dashboard/evaluations",
    );
  });
});
