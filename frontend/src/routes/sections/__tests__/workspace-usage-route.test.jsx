import React from "react";
import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";

import { dashboardRoutes } from "../dashboard";

function Landed() {
  const { pathname, search, hash } = useLocation();
  return <div data-testid="landed">{`${pathname}${search}${hash}`}</div>;
}

function workspaceUsage(isCloud) {
  const [dashboard] = dashboardRoutes(null, null, {
    isCloud,
    omega: { enabled: true, pending: false },
  });
  const inside = (routes, path) => routes.find((r) => r.path === path);
  const settings = inside(dashboard.children, "settings");
  const workspace = inside(settings.children, "workspace");
  return inside(inside(workspace.children, ":workspaceId").children, "usage");
}

describe("the older usage page of one workspace", () => {
  it.each([true, false])(
    "leads an old link to Usage & Billing (cloud: %s)",
    (isCloud) => {
      const { getByTestId } = render(
        <MemoryRouter
          initialEntries={["/dashboard/settings/workspace/ws-1/usage?a=1#b"]}
        >
          <Routes>
            <Route
              path="/dashboard/settings/workspace/:workspaceId/usage"
              element={workspaceUsage(isCloud).element}
            />
            <Route path="*" element={<Landed />} />
          </Routes>
        </MemoryRouter>,
      );
      expect(getByTestId("landed").textContent).toBe(
        "/dashboard/settings/usage-summary?a=1#b",
      );
    },
  );
});
