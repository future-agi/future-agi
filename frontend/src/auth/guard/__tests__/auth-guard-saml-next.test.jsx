import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AuthGuard from "../auth-guard";

const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  const initialize = vi.fn();
  return {
    replace,
    initialize,
    router: { replace, push },
    mode: { isOSS: false },
  };
});

vi.mock("src/routes/hooks", () => ({
  useRouter: () => mocks.router,
}));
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
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    loading: false,
    authenticated: true,
    method: "jwt",
    user: null,
    initialize: mocks.initialize,
  }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "Org",
    currentOrganizationDisplayName: "Org",
    isReady: true,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => ({ isOSS: mocks.mode.isOSS, isSuccess: true }),
  usePostLoginPath: () => "/dashboard/falcon-ai",
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "workspace_viewer" },
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    auth: { awsLaunchClaim: "/accounts/aws-marketplace/launch-claim/" },
  },
}));

function renderGuard() {
  render(
    <AuthGuard>
      <div>protected content</div>
    </AuthGuard>,
  );
}

describe("auth guard SAML next path", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    mocks.mode.isOSS = false;
    window.history.replaceState({}, "", "/dashboard/develop");
  });

  it.each([
    "//other.example",
    "/\\other.example",
    "/\t/other.example",
    "https://other.example",
  ])("keeps post-login navigation inside the app (next=%j)", async (next) => {
    sessionStorage.setItem("fai_saml_next", next);

    renderGuard();

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
  });

  it("returns to an in-app SAML next path", () => {
    sessionStorage.setItem("fai_saml_next", "/dashboard/observe?tab=runs");

    renderGuard();

    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/observe?tab=runs");
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
  });

  it.each(["/dashboard/falcon-ai", "/dashboard%2Ffalcon-ai/abc"])(
    "does not follow a Falcon AI next path on self-hosted (next=%j)",
    async (next) => {
      mocks.mode.isOSS = true;
      sessionStorage.setItem("fai_saml_next", next);

      renderGuard();

      expect(await screen.findByText("protected content")).toBeInTheDocument();
      expect(mocks.replace).not.toHaveBeenCalled();
      expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
    },
  );

  it("returns to a Falcon AI next path on cloud", () => {
    sessionStorage.setItem("fai_saml_next", "/dashboard/falcon-ai");

    renderGuard();

    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/falcon-ai");
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
  });
});
