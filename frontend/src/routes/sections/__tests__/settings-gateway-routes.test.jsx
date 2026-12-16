/* eslint-disable react/prop-types */
import React, { Suspense } from "react";
import { MemoryRouter, Outlet, useRoutes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

vi.mock("src/auth/guard", () => ({
  AuthGuard: ({ children }) => <>{children}</>,
}));
vi.mock("../../components/role-protection", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("../../components/workspace-role-protection", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => <div data-testid="dashboard-layout">{children}</div>,
}));
vi.mock("src/pages/dashboard/settings/SettingsLayout", () => ({
  default: () => (
    <div data-testid="settings-layout">
      <Outlet />
    </div>
  ),
}));
vi.mock("src/sections/gateway/components/GatewayGuard", () => ({
  default: () => <div data-testid="gateway-guard-blocked">GatewayGuard</div>,
}));
vi.mock("src/sections/gateway/context/GatewayContext", () => ({
  GatewayProvider: ({ children }) => <>{children}</>,
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  getPageViewEvent: () => null,
  trackEvent: vi.fn(),
}));
vi.mock("src/pages/dashboard/settings/AIProviders", () => ({
  default: () => (
    <div data-testid="settings-ai-providers-page">AI Providers Page</div>
  ),
}));
vi.mock("src/pages/dashboard/settings/Integrations", () => ({
  default: () => (
    <div data-testid="settings-integrations-page">Integrations Page</div>
  ),
}));
vi.mock("src/pages/dashboard/settings/Developer", () => ({
  default: () => (
    <div data-testid="settings-developer-page">
      <div data-testid="settings-as-code-section">Settings as Code</div>
    </div>
  ),
}));

import { dashboardRoutes } from "../dashboard";

function RouteHarness({ routes }) {
  const element = useRoutes(routes);
  const loc = useLocation();
  return (
    <>
      <div data-testid="current-pathname">{loc.pathname}</div>
      <Suspense fallback={<div>loading</div>}>{element}</Suspense>
    </>
  );
}

describe("Settings routes render directly without GatewayGuard redirect", () => {
  const routes = dashboardRoutes(
    "Owner",
    false,
    false,
    null,
    "Owner",
    true,
    {},
  );

  it.each([
    ["/dashboard/settings/ai-providers", "settings-ai-providers-page"],
    ["/dashboard/settings/integrations", "settings-integrations-page"],
    ["/dashboard/settings/developer", "settings-developer-page"],
  ])(
    "renders %s directly without redirecting into GatewayGuard",
    async (path, expectedTestId) => {
      render(
        <MemoryRouter initialEntries={[path]}>
          <RouteHarness routes={routes} />
        </MemoryRouter>,
      );

      expect(await screen.findByTestId(expectedTestId)).toBeInTheDocument();
      expect(screen.getByTestId("current-pathname")).toHaveTextContent(path);
      expect(
        screen.queryByTestId("gateway-guard-blocked"),
      ).not.toBeInTheDocument();
      if (path === "/dashboard/settings/developer") {
        expect(
          screen.getByTestId("settings-as-code-section"),
        ).toBeInTheDocument();
      }
    },
  );
});
