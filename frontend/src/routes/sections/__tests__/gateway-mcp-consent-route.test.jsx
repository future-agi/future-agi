import React from "react";
import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import Router from "../index";

// The real route tree. The consent pages are stubbed so the test only shows
// which page each OAuth consent URL lands on.
vi.mock("src/pages/mcp/GatewayOAuthConsent", () => ({
  default: () => <p>gateway consent page</p>,
}));
vi.mock("src/pages/mcp/OAuthConsent", () => ({
  default: () => <p>mcp consent page</p>,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Owner" },
    authenticated: true,
  }),
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return Object.fromEntries(Object.keys(actual).map((name) => [name, pass]));
});
vi.mock("src/layouts/dashboard", () => ({
  default: ({ children }) => children ?? <Outlet />,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({
    isOSS: false,
    isCloud: true,
    isSuccess: true,
    isLoading: false,
  }),
  usePostLoginPath: () => "/dashboard/develop",
}));

function CurrentUrl() {
  return <p data-testid="url">{useLocation().pathname}</p>;
}

function renderAt(url) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[url]}>
        <Router />
        <CurrentUrl />
      </MemoryRouter>
    </HelmetProvider>,
  );
}

describe("MCP OAuth consent routes", () => {
  it("shows the gateway consent page at the URL the gateway backend builds", async () => {
    renderAt("/gateway/mcp/authorize?request=pending-request-for-client");
    expect(
      await screen.findByText("gateway consent page", {}, { timeout: 5000 }),
    ).toBeTruthy();
    expect(screen.getByTestId("url")).toHaveTextContent(
      "/gateway/mcp/authorize",
    );
  });

  it("keeps the MCP server consent page at /mcp/authorize", async () => {
    renderAt("/mcp/authorize?request_id=pending-request");
    expect(
      await screen.findByText("mcp consent page", {}, { timeout: 5000 }),
    ).toBeTruthy();
  });
});
