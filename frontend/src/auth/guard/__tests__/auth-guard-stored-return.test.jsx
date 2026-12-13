import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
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
    authenticated: false,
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
  usePostLoginPath: () => "/dashboard/falcon-ai",
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "workspace_viewer" },
}));

const CURRENT_PATH = "/dashboard/develop";

// A plain object stands in for window.location and records every full page
// load the guard could start (href assignment, assign or replace).
let assigned;
let origin;

function stubLocation(search) {
  assigned = [];
  const stub = {
    origin,
    protocol: new URL(origin).protocol,
    host: new URL(origin).host,
    pathname: CURRENT_PATH,
    search,
    hash: "",
    get href() {
      return `${origin}${CURRENT_PATH}${search}`;
    },
    set href(value) {
      assigned.push(value);
    },
    assign: (value) => assigned.push(value),
    replace: (value) => assigned.push(value),
  };
  vi.stubGlobal("location", stub);
}

function renderGuard() {
  render(
    <AuthGuard>
      <div>protected content</div>
    </AuthGuard>,
  );
}

// Single sign-on sessions start from the one-time handoff that main.jsx
// redeems (src/auth/handoff-redeem.js, where the stored return path is
// tested). The guard takes no tokens from the address.
describe("auth guard with sign-in values in the address", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    origin = window.location.origin;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    "?sso_token=token-value",
    "?access_token=token-value&refresh_token=refresh-value&is_new_user=true",
  ])("stores nothing from %s and sends the visitor to sign in", (search) => {
    stubLocation(search);
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");

    renderGuard();

    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(localStorage.getItem("isNewOAuthSignup")).toBeNull();
    // The stored return path stays for the next sign-in.
    expect(localStorage.getItem("redirectUrl")).toBe(
      "/dashboard/observe?tab=runs",
    );
    expect(localStorage.getItem("initial-render")).toBeNull();
    expect(assigned).toEqual([]);
    expect(mocks.initialize).not.toHaveBeenCalled();

    // The login page gets the current address as its returnTo.
    expect(mocks.replace).toHaveBeenCalledTimes(1);
    const [href] = mocks.replace.mock.calls[0];
    const target = new URL(href, origin);
    expect(target.pathname).toBe("/auth/jwt/login");
    expect(target.searchParams.get("returnTo")).toBe(
      `${CURRENT_PATH}${search}`,
    );
  });

  it("restores a stored session instead of redirecting", () => {
    stubLocation("");
    localStorage.setItem("accessToken", "stored-token");

    renderGuard();

    expect(mocks.initialize).toHaveBeenCalledTimes(1);
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(assigned).toEqual([]);
  });
});
