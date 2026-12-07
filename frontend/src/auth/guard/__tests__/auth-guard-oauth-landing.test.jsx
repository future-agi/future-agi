import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import AuthGuard from "../auth-guard";

const KEY = "pendingInviteAccept";

const mocks = vi.hoisted(() => ({
  auth: {
    loading: false,
    authenticated: false,
    method: "jwt",
    user: null,
    initialize: () => {},
  },
  router: { replace: () => {}, push: () => {} },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "",
    currentOrganizationDisplayName: "",
    isReady: false,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/routes/hooks", () => ({
  useRouter: () => mocks.router,
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => null,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({ ROLES: {} }));

describe("AuthGuard on an OAuth or SSO landing", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  it("drops an invite kept for a normal sign-in", () => {
    sessionStorage.setItem(
      KEY,
      JSON.stringify({ uuid: "user-1", token: "SYNTHETIC-ACCEPT-CODE-4f2e" }),
    );
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop?access_token=synthetic-access&refresh_token=synthetic-refresh",
    );

    render(
      <AuthGuard>
        <div>Inside</div>
      </AuthGuard>,
    );

    expect(localStorage.getItem("accessToken")).toBe("synthetic-access");
    expect(localStorage.getItem("refreshToken")).toBe("synthetic-refresh");
    expect(sessionStorage.getItem(KEY)).toBeNull();
  });
});
