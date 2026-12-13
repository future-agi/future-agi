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
    auth: { current: null },
  };
});

vi.mock("src/routes/hooks", () => ({
  useRouter: () => mocks.router,
}));
vi.mock("src/routes/paths", () => ({
  paths: {
    inviteJoinPrefix: "/invite/join/",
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
  useAuthContext: () => mocks.auth.current,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "",
    currentOrganizationDisplayName: "",
    isReady: true,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "workspace_viewer" },
}));

const LINK = "/invite/join/x/y";

function renderAtLink() {
  window.history.replaceState({}, "", LINK);
  render(
    <AuthGuard>
      <div>Invite page</div>
    </AuthGuard>,
  );
}

describe("AuthGuard on an invite link", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it("keeps someone in no organization on the link", () => {
    mocks.auth.current = {
      loading: false,
      authenticated: true,
      method: "jwt",
      user: {
        id: "user-1",
        email: "member@example.com",
        onboarding_completed: true,
        requires_org_setup: true,
      },
      initialize: mocks.initialize,
    };

    renderAtLink();

    expect(screen.getByText("Invite page")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalledWith("/auth/jwt/org-removed");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it("sends a signed-out visit to sign in, then back to the link", () => {
    mocks.auth.current = {
      loading: false,
      authenticated: false,
      method: "jwt",
      user: null,
      initialize: mocks.initialize,
    };

    renderAtLink();

    expect(mocks.replace).toHaveBeenCalledWith(
      `/auth/jwt/login?returnTo=${encodeURIComponent(LINK)}`,
    );
    expect(mocks.initialize).not.toHaveBeenCalled();
    expect(screen.queryByText("Invite page")).toBeNull();
  });
});
