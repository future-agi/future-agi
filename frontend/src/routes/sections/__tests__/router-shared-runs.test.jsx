import React from "react";
import { render, screen } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Outlet, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import Router from "../index";

const authState = { user: null };

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));
vi.mock("src/auth/guard", async (importOriginal) => {
  const actual = await importOriginal();
  const pass = ({ children }) => children ?? <Outlet />;
  return {
    ...Object.fromEntries(Object.keys(actual).map((name) => [name, pass])),
    AuthGuard: () => <div data-testid="auth-guard-blocked" />,
  };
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
vi.mock("src/pages/shared/SharedRunReport", () => ({
  default: () => <div data-testid="shared-run-report-page">Public Report</div>,
}));

function CurrentUrl() {
  return <p data-testid="url">{useLocation().pathname}</p>;
}

function renderLoggedOutAt(url) {
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[url]}>
        <Router />
        <CurrentUrl />
      </MemoryRouter>
    </HelmetProvider>,
  );
}

describe("Public shared run report routes", () => {
  beforeEach(() => {
    authState.user = null;
  });

  it("renders SharedRunReport logged out on /shared-runs/:token without AuthGuard", async () => {
    renderLoggedOutAt("/shared-runs/shr_public_token_1");

    expect(
      await screen.findByTestId(
        "shared-run-report-page",
        {},
        { timeout: 10000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("url")).toHaveTextContent(
      "/shared-runs/shr_public_token_1",
    );
    expect(screen.queryByTestId("auth-guard-blocked")).not.toBeInTheDocument();
  });

  it("renders SharedRunReport logged out on /shared/runs/:token without AuthGuard", async () => {
    renderLoggedOutAt("/shared/runs/shr_public_token_2");

    expect(
      await screen.findByTestId(
        "shared-run-report-page",
        {},
        { timeout: 10000 },
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("url")).toHaveTextContent(
      "/shared/runs/shr_public_token_2",
    );
    expect(screen.queryByTestId("auth-guard-blocked")).not.toBeInTheDocument();
  });
});
