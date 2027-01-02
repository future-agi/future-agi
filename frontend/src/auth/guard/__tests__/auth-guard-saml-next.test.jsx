import React, { useMemo } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { PRODUCT, writeLastProduct } from "src/sections/omega/shell/products";
import AuthGuard from "../auth-guard";

const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  const initialize = vi.fn();
  return {
    replace,
    initialize,
    router: { replace, push },
    realRouter: false,
    user: null,
    mode: { isOSS: false },
  };
});

vi.mock("src/routes/hooks", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useRouter: () => {
      const real = actual.useRouter();
      const spied = useMemo(
        () => ({
          ...real,
          replace: (href) => {
            mocks.replace(href);
            real.replace(href);
          },
        }),
        [real],
      );
      return mocks.realRouter ? spied : mocks.router;
    },
  };
});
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
    user: mocks.user,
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
    mocks.realRouter = false;
    mocks.user = null;
    mocks.mode.isOSS = false;
    window.history.replaceState({}, "", "/dashboard/develop");
  });

  afterEach(() => {
    vi.unstubAllEnvs();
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

  it("renders children without hanging when SAML next matches current /dashboard/develop route (real router)", async () => {
    mocks.realRouter = true;
    sessionStorage.setItem("fai_saml_next", "/dashboard/develop");

    renderGuard();

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
  });

  it("updates query and renders children without hanging when SAML next changes only query on /dashboard/develop (real router)", async () => {
    mocks.realRouter = true;
    sessionStorage.setItem("fai_saml_next", "/dashboard/develop?tab=mine");

    renderGuard();

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/develop?tab=mine");
    expect(window.location.search).toBe("?tab=mine");
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
  });

  it("routes default SAML next (/dashboard/develop) to the user's remembered AI Gateway section and settles cleanly (real router)", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    mocks.realRouter = true;
    mocks.user = { id: "user-1" };
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    sessionStorage.setItem("fai_saml_next", "/dashboard/develop");

    renderGuard();

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/gateway");
    expect(window.location.pathname).toBe("/dashboard/gateway");
    expect(localStorage.getItem("initial-render")).toBe("done");
  });

  it("navigates to a different pathname and settles to children with the real router", async () => {
    mocks.realRouter = true;
    sessionStorage.setItem("fai_oauth_handoff", "1");
    localStorage.setItem("redirectUrl", "/dashboard/observe");

    renderGuard();

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/observe");
    expect(window.location.pathname).toBe("/dashboard/observe");
    expect(localStorage.getItem("initial-render")).toBe("done");
  });
});
