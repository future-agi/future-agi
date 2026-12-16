import React from "react";
import { render, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

// AuthGuard with its hooks stubbed. The AWS Marketplace link module and its
// sessionStorage hand-off are real; only the HTTP client is replaced.
const { authState, router, axios, enqueueSnackbar, CLAIM_PATH } = vi.hoisted(
  () => ({
    authState: {
      authenticated: false,
      loading: false,
      method: "jwt",
      user: null,
      initialize: vi.fn(),
    },
    router: { replace: vi.fn(), push: vi.fn() },
    axios: { post: vi.fn() },
    enqueueSnackbar: vi.fn(),
    CLAIM_PATH: "/accounts/aws-marketplace/launch-claim/",
  }),
);

vi.mock("src/auth/hooks", () => ({ useAuthContext: () => authState }));
vi.mock("src/routes/hooks", () => ({ useRouter: () => router }));
vi.mock("src/routes/paths", () => ({
  paths: {
    auth: {
      jwt: {
        login: "/auth/jwt/login",
        org_removed: "/auth/jwt/org-removed",
      },
    },
  },
}));
vi.mock("src/components/loading-screen", () => ({ SplashScreen: () => null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "Example organization",
    currentOrganizationDisplayName: "Example organization",
    isReady: true,
  }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "Workspace Viewer" },
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: false }),
  usePostLoginPath: () => "/dashboard/develop",
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar }),
}));
vi.mock("src/utils/axios", () => ({
  default: axios,
  endpoints: { auth: { awsLaunchClaim: CLAIM_PATH } },
}));

import AuthGuard from "../auth-guard";
import { AWS_LINK_CODE_STORAGE_KEY } from "../../aws-marketplace-link";
import { safeInAppPath } from "src/utils/safeInAppPath";

const renderGuard = () =>
  render(
    <AuthGuard>
      <div>Protected page</div>
    </AuthGuard>,
  );

describe("AuthGuard", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    router.replace.mockReset();
    router.push.mockReset();
    axios.post.mockReset();
    enqueueSnackbar.mockReset();
    authState.initialize.mockReset();
    authState.authenticated = false;
    authState.user = null;
    window.history.replaceState(null, "", "/");
  });

  it("does not take access or refresh tokens from the address", () => {
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop?access_token=a&tab=keys&refresh_token=b",
    );

    renderGuard();

    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(router.replace).toHaveBeenCalledTimes(1);
    const login = new URL(
      router.replace.mock.calls[0][0],
      window.location.origin,
    );
    expect(login.pathname).toBe("/auth/jwt/login");
    // Sign-in stores this return path; it keeps the ordinary parameter only.
    const returnTo = login.searchParams.get("returnTo");
    expect(returnTo).toBe("/dashboard/develop?tab=keys");
    expect(safeInAppPath(returnTo)).toBe("/dashboard/develop?tab=keys");
    expect(login.href).not.toContain("access_token");
    expect(login.href).not.toContain("refresh_token");
  });

  it("keeps an address without tokens unchanged in the return path", () => {
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop?q=a%20b&tab=keys",
    );

    renderGuard();

    expect(router.replace).toHaveBeenCalledTimes(1);
    const login = new URL(
      router.replace.mock.calls[0][0],
      window.location.origin,
    );
    expect(login.searchParams.get("returnTo")).toBe(
      "/dashboard/develop?q=a%20b&tab=keys",
    );
  });

  it("claims a pending marketplace link code once after sign-in", async () => {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, "synthetic-code");
    localStorage.setItem("initial-render", "done");
    axios.post.mockResolvedValue({ status: 200 });
    authState.authenticated = true;
    authState.user = { onboarding_completed: true, organization_role: "Owner" };

    const view = renderGuard();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "AWS Marketplace subscription linked.",
        { variant: "success" },
      ),
    );

    // A later render with a new user object does not claim again.
    authState.user = { ...authState.user };
    view.rerender(
      <AuthGuard>
        <div>Protected page</div>
      </AuthGuard>,
    );
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(axios.post).toHaveBeenCalledWith(CLAIM_PATH, {
      code: "synthetic-code",
    });
    expect(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY)).toBeNull();
  });

  it("does not claim before sign-in", async () => {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, "synthetic-code");

    renderGuard();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(axios.post).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY)).toBe(
      "synthetic-code",
    );
  });
});
