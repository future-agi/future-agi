import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/react";
import AuthGuard from "../auth-guard";

const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  const initialize = vi.fn();
  const post = vi.fn();
  return {
    replace,
    initialize,
    post,
    router: { replace, push },
    mode: { isOSS: false },
    auth: { authenticated: false, user: null },
    postLoginPath: { current: "/dashboard/falcon-ai" },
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
    authenticated: mocks.auth.authenticated,
    method: "jwt",
    user: mocks.auth.user,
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
  usePostLoginPath: () => mocks.postLoginPath.current,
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
  default: { post: mocks.post, defaults: { headers: { common: {} } } },
  endpoints: {
    auth: {
      awsLaunchClaim: "/accounts/aws-marketplace/launch-claim/",
      handoffRedeem: "/accounts/handoff/redeem/",
    },
  },
}));

const CURRENT_PATH = "/dashboard/develop";
const SSO_SEARCH = "?sso_code=handoff-code";

// The guard finishes the single sign-on round trip with a full page load
// (window.location.href = ...), which jsdom cannot perform. A plain object
// stands in for window.location and records every href assignment.
let assigned;
let origin;

function stubLocation(
  pathname = CURRENT_PATH,
  search = SSO_SEARCH,
  hash = "",
) {
  assigned = [];
  const stub = {
    origin,
    protocol: new URL(origin).protocol,
    host: new URL(origin).host,
    pathname,
    search,
    hash,
    get href() {
      return `${origin}${pathname}${search}${hash}`;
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

describe("auth guard stored return path after single sign-on", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    mocks.mode.isOSS = false;
    mocks.auth.authenticated = false;
    mocks.auth.user = null;
    mocks.postLoginPath.current = "/dashboard/falcon-ai";
    origin = window.location.origin;
    stubLocation();
    mocks.post.mockResolvedValue({
      data: { access: "token-value", refresh: null },
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each(["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"])(
    "keeps the navigation target an in-app path (stored=%j)",
    async (stored) => {
      localStorage.setItem("redirectUrl", stored);

      renderGuard();

      // The single sign-on branch redeemed the code and consumed redirectUrl.
      await waitFor(() => expect(assigned).toEqual([CURRENT_PATH]));
      expect(mocks.post).toHaveBeenCalledWith(
        "/accounts/handoff/redeem/",
        { code: "handoff-code", kind: "sso" },
        { withCredentials: true, headers: { Authorization: "" } },
      );
      expect(localStorage.getItem("accessToken")).toBe("token-value");
      expect(localStorage.getItem("redirectUrl")).toBeNull();
      expect(localStorage.getItem("initial-render")).toBeNull();
      expect(mocks.replace).not.toHaveBeenCalled();

      // It reloaded the current in-app path instead of the stored value.
      const target = new URL(assigned[0], origin);
      expect(target.origin).toBe(origin);
      expect(assigned[0]).toBe(target.pathname);
    },
  );

  it("returns to a stored in-app path", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");

    renderGuard();

    await waitFor(() =>
      expect(assigned).toEqual(["/dashboard/observe?tab=runs"]),
    );
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(localStorage.getItem("accessToken")).toBe("token-value");
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it.each(["/dashboard/falcon-ai", "/Dashboard/Falcon-AI/abc"])(
    "drops a stored Falcon AI page on self-hosted (stored=%j)",
    async (stored) => {
      mocks.mode.isOSS = true;
      localStorage.setItem("redirectUrl", stored);

      renderGuard();

      await waitFor(() => expect(assigned).toEqual([CURRENT_PATH]));
      expect(localStorage.getItem("redirectUrl")).toBeNull();
      // initial-render stays unset, so the first-load redirect still picks
      // the self-hosted default page.
      expect(localStorage.getItem("initial-render")).toBeNull();
      expect(localStorage.getItem("accessToken")).toBe("token-value");
    },
  );

  it("returns to a stored Falcon AI page on cloud", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");

    renderGuard();

    await waitFor(() => expect(assigned).toEqual(["/dashboard/falcon-ai"]));
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("redeems sso_code and is_new_user from the URL fragment", async () => {
    const replaceStateSpy = vi.spyOn(window.history, "replaceState");
    stubLocation(CURRENT_PATH, "", "#sso_code=fragment-code&is_new_user=true");

    renderGuard();

    await waitFor(() => expect(assigned).toEqual([CURRENT_PATH]));
    expect(mocks.post).toHaveBeenCalledWith(
      "/accounts/handoff/redeem/",
      { code: "fragment-code", kind: "sso" },
      { withCredentials: true, headers: { Authorization: "" } },
    );
    expect(localStorage.getItem("accessToken")).toBe("token-value");
    expect(localStorage.getItem("isNewOAuthSignup")).toBe("1");
    expect(replaceStateSpy).toHaveBeenCalledWith(null, "", CURRENT_PATH);
    replaceStateSpy.mockRestore();
  });

  it("prefers fragment sso_code over query and strips both while keeping other params", async () => {
    const replaceStateSpy = vi.spyOn(window.history, "replaceState");
    stubLocation(
      CURRENT_PATH,
      "?sso_code=query-code&tab=runs",
      "#sso_code=fragment-code",
    );

    renderGuard();

    await waitFor(() => expect(assigned).toEqual([CURRENT_PATH]));
    expect(mocks.post).toHaveBeenCalledWith(
      "/accounts/handoff/redeem/",
      { code: "fragment-code", kind: "sso" },
      { withCredentials: true, headers: { Authorization: "" } },
    );
    expect(replaceStateSpy).toHaveBeenCalledWith(
      null,
      "",
      `${CURRENT_PATH}?tab=runs`,
    );
    replaceStateSpy.mockRestore();
  });

  it("never signs in with a legacy sso_token from the URL fragment", () => {
    stubLocation(CURRENT_PATH, "", "#sso_token=fragment-token");

    renderGuard();

    expect(mocks.post).not.toHaveBeenCalled();
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(assigned).toEqual([]);
  });

  it("strips fragment sso_token when already authenticated", () => {
    const replaceStateSpy = vi.spyOn(window.history, "replaceState");
    mocks.auth.authenticated = true;
    stubLocation(CURRENT_PATH, "?tab=runs", "#sso_token=fragment-token");

    renderGuard();

    expect(replaceStateSpy).toHaveBeenCalledWith(
      null,
      "",
      `${CURRENT_PATH}?tab=runs`,
    );
    expect(assigned).toEqual([]);
    replaceStateSpy.mockRestore();
  });
});

describe("auth guard login redirect", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    mocks.mode.isOSS = false;
    mocks.auth.authenticated = false;
    mocks.auth.user = null;
    mocks.postLoginPath.current = "/dashboard/falcon-ai";
    origin = window.location.origin;
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each(["/dashboard/falcon-ai", "/dashboard/settings/connectors"])(
    "leaves out returnTo for a Falcon AI page on self-hosted (path=%j)",
    (pathname) => {
      mocks.mode.isOSS = true;
      stubLocation(pathname, "");

      renderGuard();

      expect(mocks.replace).toHaveBeenCalledTimes(1);
      expect(mocks.replace).toHaveBeenCalledWith("/auth/jwt/login");
    },
  );

  it("keeps returnTo for another page on self-hosted", () => {
    mocks.mode.isOSS = true;
    stubLocation("/dashboard/observe", "?tab=runs");

    renderGuard();

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(
      `/auth/jwt/login?${new URLSearchParams({
        returnTo: "/dashboard/observe?tab=runs",
      })}`,
    );
  });

  it("keeps returnTo for a Falcon AI page on cloud", () => {
    stubLocation("/dashboard/falcon-ai", "");

    renderGuard();

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(
      `/auth/jwt/login?${new URLSearchParams({
        returnTo: "/dashboard/falcon-ai",
      })}`,
    );
  });
});
