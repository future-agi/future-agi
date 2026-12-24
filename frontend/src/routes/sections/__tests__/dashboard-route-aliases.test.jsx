import React from "react";
import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { dashboardRoutes } from "../dashboard";

function Landed() {
  const { pathname } = useLocation();
  return <div data-testid="landed">{pathname}</div>;
}

function getDashboardChildren() {
  const [dashboard] = dashboardRoutes(null, null, {
    isCloud: true,
    omega: { enabled: true, pending: false },
  });
  return dashboard.children;
}

function renderRedirectRoute(routePath, element, initialEntry) {
  const { getByTestId, unmount } = render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path={routePath} element={element} />
        <Route path="*" element={<Landed />} />
      </Routes>
    </MemoryRouter>,
  );
  const landed = getByTestId("landed").textContent;
  unmount();
  return landed;
}

describe("dashboard legacy non-billing route redirects", () => {
  it("redirects /dashboard/settings/keys to /dashboard/keys", () => {
    const settings = getDashboardChildren().find((r) => r.path === "settings");
    const keysRedirect = settings.children.find((r) => r.path === "keys");
    expect(keysRedirect).toBeTruthy();
    expect(
      renderRedirectRoute(
        "/dashboard/settings/keys",
        keysRedirect.element,
        "/dashboard/settings/keys",
      ),
    ).toBe("/dashboard/keys");
  });

  it("redirects /dashboard/evaluate and /dashboard/evaluate/* to /dashboard/evaluations", () => {
    const children = getDashboardChildren();
    const exact = children.find((r) => r.path === "evaluate");
    const wildcard = children.find((r) => r.path === "evaluate/*");
    expect(exact).toBeTruthy();
    expect(wildcard).toBeTruthy();
    expect(
      renderRedirectRoute(
        "/dashboard/evaluate",
        exact.element,
        "/dashboard/evaluate",
      ),
    ).toBe("/dashboard/evaluations");
    expect(
      renderRedirectRoute(
        "/dashboard/evaluate/*",
        wildcard.element,
        "/dashboard/evaluate/create",
      ),
    ).toBe("/dashboard/evaluations");
  });

  it("redirects /dashboard/knowledge-base and /dashboard/knowledge-base/* to /dashboard/knowledge", () => {
    const children = getDashboardChildren();
    const exact = children.find((r) => r.path === "knowledge-base");
    const wildcard = children.find((r) => r.path === "knowledge-base/*");
    expect(exact).toBeTruthy();
    expect(wildcard).toBeTruthy();
    expect(
      renderRedirectRoute(
        "/dashboard/knowledge-base",
        exact.element,
        "/dashboard/knowledge-base",
      ),
    ).toBe("/dashboard/knowledge");
    expect(
      renderRedirectRoute(
        "/dashboard/knowledge-base/*",
        wildcard.element,
        "/dashboard/knowledge-base/kb-1",
      ),
    ).toBe("/dashboard/knowledge");
  });
});
