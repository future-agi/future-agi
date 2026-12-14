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
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    auth: { awsLaunchClaim: "/accounts/aws-marketplace/launch-claim/" },
  },
}));

const CURRENT_PATH = "/dashboard/develop";

// The guard finishes the single sign-on round trip with a full page load
// (window.location.href = ...), which jsdom cannot perform. A plain object
// stands in for window.location and records every href assignment.
let assigned;
let origin;

function stubLocation() {
  assigned = [];
  const stub = {
    origin,
    protocol: new URL(origin).protocol,
    host: new URL(origin).host,
    pathname: CURRENT_PATH,
    search: "?sso_token=token-value",
    hash: "",
    get href() {
      return `${origin}${CURRENT_PATH}?sso_token=token-value`;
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
    origin = window.location.origin;
    stubLocation();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each(["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"])(
    "keeps the navigation target an in-app path (stored=%j)",
    (stored) => {
      localStorage.setItem("redirectUrl", stored);

      renderGuard();

      // The single sign-on branch ran: the token was kept and the stored
      // value was consumed.
      expect(localStorage.getItem("accessToken")).toBe("token-value");
      expect(localStorage.getItem("redirectUrl")).toBeNull();
      expect(localStorage.getItem("initial-render")).toBeNull();
      expect(mocks.replace).not.toHaveBeenCalled();

      // It reloaded the current in-app path instead of the stored value.
      expect(assigned).toEqual([CURRENT_PATH]);
      const target = new URL(assigned[0], origin);
      expect(target.origin).toBe(origin);
      expect(assigned[0]).toBe(target.pathname);
    },
  );

  it("returns to a stored in-app path", () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");

    renderGuard();

    expect(assigned).toEqual(["/dashboard/observe?tab=runs"]);
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(localStorage.getItem("accessToken")).toBe("token-value");
    expect(mocks.replace).not.toHaveBeenCalled();
  });
});
