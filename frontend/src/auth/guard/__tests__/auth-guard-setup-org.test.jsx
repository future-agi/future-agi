import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import AuthGuard from "../auth-guard";

const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  const initialize = vi.fn();
  return {
    replace,
    initialize,
    router: { replace, push },
  };
});

vi.mock("src/routes/hooks", () => ({
  useRouter: () => mocks.router,
}));
vi.mock("src/routes/paths", () => ({
  paths: {
    dashboard: { falconAI: "/dashboard/falcon-ai" },
    auth: {
      jwt: {
        login: "/auth/jwt/login",
        org_removed: "/auth/jwt/org-removed",
        setup_org: "/auth/jwt/setup-org",
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    loading: false,
    authenticated: true,
    method: "jwt",
    user: {
      id: "user-1",
      email: "owner@example.com",
      organization_role: "Owner",
      onboarding_completed: true,
      requires_org_setup: false,
    },
    initialize: mocks.initialize,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "example",
    currentOrganizationDisplayName: "example",
    isReady: true,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "workspace_viewer" },
}));

describe("AuthGuard onboarding org-name reload persistence", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it("keeps owners on /auth/jwt/setup-org?step=2 after reload even when profile onboarding_completed is true", () => {
    window.history.replaceState({}, "", "/auth/jwt/setup-org?step=2");

    render(
      <AuthGuard>
        <div>Organization Name Step</div>
      </AuthGuard>,
    );

    expect(screen.getByText("Organization Name Step")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(localStorage.getItem("initial-render")).toBeNull();
  });

  it("keeps owners on /auth/jwt/setup-org without query params so org naming can be completed", () => {
    window.history.replaceState({}, "", "/auth/jwt/setup-org");

    render(
      <AuthGuard>
        <div>Setup Org Wizard</div>
      </AuthGuard>,
    );

    expect(screen.getByText("Setup Org Wizard")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("still redirects initial-render owners on non-setup routes to the post-login dashboard", () => {
    window.history.replaceState({}, "", "/dashboard/get-started");

    render(
      <AuthGuard>
        <div>Get Started</div>
      </AuthGuard>,
    );

    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/develop");
    expect(localStorage.getItem("initial-render")).toBe("done");
  });

  it("preserves direct deep links to simulate environments on initial render", () => {
    window.history.replaceState(
      {},
      "",
      "/dashboard/simulate/environments/env-123?tab=overview",
    );

    render(
      <AuthGuard>
        <div>Environment Workspace</div>
      </AuthGuard>,
    );

    expect(screen.getByText("Environment Workspace")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(localStorage.getItem("initial-render")).toBe("done");
  });
});
