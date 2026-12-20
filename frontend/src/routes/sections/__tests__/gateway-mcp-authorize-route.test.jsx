import PropTypes from "prop-types";
import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";

import Router from "../index";

function MockAuthGuard({ children }) {
  return <div data-testid="auth-guard">{children}</div>;
}
MockAuthGuard.propTypes = {
  children: PropTypes.node,
};

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    authenticated: true,
    user: { organization_role: "MEMBER" },
  }),
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return {
    ...Object.fromEntries(Object.keys(actual).map((name) => [name, pass])),
    AuthGuard: (props) => <MockAuthGuard {...props} />,
  };
});
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));
vi.mock("src/pages/mcp/GatewayOAuthConsent", () => ({
  default: () => <div data-testid="gateway-oauth-consent">Gateway Consent</div>,
}));
vi.mock("src/pages/mcp/OAuthConsent", () => ({
  default: () => (
    <div data-testid="platform-oauth-consent">Platform Consent</div>
  ),
}));

function renderAt(url) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["deployment-info"], {
    data: { result: { mode: "cloud" } },
  });
  return render(
    <QueryClientProvider client={client}>
      <HelmetProvider>
        <MemoryRouter initialEntries={[url]}>
          <Router />
        </MemoryRouter>
      </HelmetProvider>
    </QueryClientProvider>,
  );
}

describe("Gateway MCP OAuth authorize route wiring", () => {
  it("mounts GatewayOAuthConsent inside AuthGuard at /gateway/mcp/authorize", async () => {
    renderAt("/gateway/mcp/authorize?request=req-123");

    const consent = await screen.findByTestId("gateway-oauth-consent");
    expect(consent).toBeInTheDocument();
    expect(screen.getByTestId("auth-guard")).toContainElement(consent);
    expect(
      screen.queryByTestId("platform-oauth-consent"),
    ).not.toBeInTheDocument();
  });

  it("keeps /mcp/authorize wired to platform OAuthConsent", async () => {
    renderAt("/mcp/authorize?request=req-456");

    const consent = await screen.findByTestId("platform-oauth-consent");
    expect(consent).toBeInTheDocument();
    expect(screen.getByTestId("auth-guard")).toContainElement(consent);
    expect(
      screen.queryByTestId("gateway-oauth-consent"),
    ).not.toBeInTheDocument();
  });
});
