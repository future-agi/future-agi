import React, { useMemo } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AuthGuard from "../auth-guard";

const POST_LOGIN = "/dashboard/falcon-ai";
const WAITLIST = "/auth/jwt/waitlist";
const SETUP_ORG = "/auth/jwt/setup-org";

const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  return {
    replace,
    initialize: vi.fn(),
    router: { replace, push },
    realRouter: false,
    auth: null,
  };
});

// The mock router by default; the real one (spied) when `realRouter` is set.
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
    // config-global reads this when the guard's imports pull in the logger.
    dashboard: { falconAI: "/dashboard/falcon-ai" },
    auth: {
      jwt: {
        login: "/auth/jwt/login",
        org_removed: "/auth/jwt/org-removed",
        setup_org: "/auth/jwt/setup-org",
        waitlist: "/auth/jwt/waitlist",
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationName: "Org",
    currentOrganizationDisplayName: "Org",
    isReady: true,
  }),
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  // dev's guard reads the deployment mode for the self-hosted return paths.
  useDeploymentMode: () => ({ isOSS: false, isSuccess: true }),
  usePostLoginPath: () => "/dashboard/falcon-ai",
}));
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "workspace_viewer" },
}));

const setUser = (user) => {
  mocks.auth = {
    loading: false,
    authenticated: true,
    method: "jwt",
    user,
    initialize: mocks.initialize,
  };
};

// Set up enough that the pre-gate code would send this user to postLoginPath.
const onboardedOwner = (extra) => ({
  id: 1,
  onboarding_completed: true,
  organization_role: "Owner",
  ...extra,
});

const guardTree = () => (
  <AuthGuard>
    <div>protected content</div>
  </AuthGuard>
);

function renderAt(path) {
  window.history.replaceState({}, "", path);
  return render(guardTree());
}

describe("auth guard waitlist gate", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.realRouter = false;
    localStorage.clear();
    sessionStorage.clear();
  });

  it("sends a gated user off a dashboard path and keeps the splash up", () => {
    setUser(
      onboardedOwner({ waitlist_status: "waitlisted", profiling_step: "done" }),
    );

    renderAt("/dashboard/develop");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(WAITLIST);
    expect(screen.getByText("loading")).toBeInTheDocument();
    expect(screen.queryByText("protected content")).not.toBeInTheDocument();
  });

  it.each([
    ["role", `${SETUP_ORG}?step=0`],
    ["goals", `${SETUP_ORG}?step=1`],
    ["building", `${SETUP_ORG}?step=3`],
  ])("sends profiling_step=%s to %s", (step, target) => {
    setUser({ waitlist_status: "priority_review", profiling_step: step });

    renderAt("/dashboard/develop");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(target);
  });

  it.each([SETUP_ORG, WAITLIST])(
    "lets a gated user stay on %s",
    async (path) => {
      setUser({ waitlist_status: "waitlisted", profiling_step: "building" });

      renderAt(path);

      expect(await screen.findByText("protected content")).toBeInTheDocument();
      expect(mocks.replace).not.toHaveBeenCalled();
    },
  );

  it("keeps the SAML next path, redirectUrl and initial-render for after the grant", () => {
    sessionStorage.setItem("fai_saml_next", "/dashboard/observe");
    localStorage.setItem("redirectUrl", "/dashboard/evals");
    setUser(
      onboardedOwner({ waitlist_status: "waitlisted", profiling_step: "done" }),
    );

    renderAt("/dashboard/develop");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(WAITLIST);
    expect(sessionStorage.getItem("fai_saml_next")).toBe("/dashboard/observe");
    expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/evals");
    expect(localStorage.getItem("initial-render")).toBeNull();
  });

  it("does not consume the SAML next path on an allowed path", async () => {
    sessionStorage.setItem("fai_saml_next", "/dashboard/observe");
    setUser(
      onboardedOwner({ waitlist_status: "waitlisted", profiling_step: "done" }),
    );

    renderAt(WAITLIST);

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("fai_saml_next")).toBe("/dashboard/observe");
  });

  it("redirects a gated user who opens /mcp/authorize", () => {
    setUser({ waitlist_status: "waitlisted", profiling_step: "done" });

    renderAt("/mcp/authorize");

    expect(mocks.replace).toHaveBeenCalledWith(WAITLIST);
    expect(screen.queryByText("protected content")).not.toBeInTheDocument();
  });

  it.each([
    ["granted", false],
    ["granted", undefined],
    [null, false],
    [undefined, undefined],
  ])(
    "keeps the SAML next path for waitlist_status=%s, org_setup_pending=%s",
    (status, pending) => {
      sessionStorage.setItem("fai_saml_next", "/dashboard/observe?tab=runs");
      setUser({ waitlist_status: status, org_setup_pending: pending });

      renderAt("/dashboard/develop");

      expect(mocks.replace).toHaveBeenCalledWith("/dashboard/observe?tab=runs");
      expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
    },
  );

  describe("org setup pending", () => {
    it.each([
      ["granted", "/dashboard/develop"],
      ["granted", "/"],
      [null, "/dashboard/develop"],
      [null, "/"],
    ])(
      "sends waitlist_status=%s on %s to org setup, not postLoginPath",
      (status, path) => {
        localStorage.setItem("redirectUrl", "/dashboard/evals");
        setUser(
          onboardedOwner({ waitlist_status: status, org_setup_pending: true }),
        );

        renderAt(path);

        expect(mocks.replace).toHaveBeenCalledTimes(1);
        expect(mocks.replace).toHaveBeenCalledWith(`${SETUP_ORG}?step=2`);
        expect(mocks.replace).not.toHaveBeenCalledWith(POST_LOGIN);
        expect(screen.getByText("loading")).toBeInTheDocument();
        expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/evals");
        expect(localStorage.getItem("initial-render")).toBeNull();
      },
    );

    it("renders org setup without a redirect", async () => {
      setUser(
        onboardedOwner({ waitlist_status: "granted", org_setup_pending: true }),
      );

      renderAt(SETUP_ORG);

      expect(await screen.findByText("protected content")).toBeInTheDocument();
      expect(mocks.replace).not.toHaveBeenCalled();
      expect(localStorage.getItem("initial-render")).toBeNull();
    });

    it("leaves MCP consent pages alone", async () => {
      setUser(
        onboardedOwner({ waitlist_status: "granted", org_setup_pending: true }),
      );

      renderAt("/mcp/authorize");

      expect(await screen.findByText("protected content")).toBeInTheDocument();
      expect(mocks.replace).not.toHaveBeenCalled();
    });

    it("uses today's postLoginPath once org setup is done", async () => {
      setUser(
        onboardedOwner({
          waitlist_status: "granted",
          org_setup_pending: false,
        }),
      );

      renderAt("/");

      expect(await screen.findByText("protected content")).toBeInTheDocument();
      expect(mocks.replace).toHaveBeenCalledWith(POST_LOGIN);
      expect(localStorage.getItem("initial-render")).toBe("done");
    });
  });

  it("does not re-run the check when an ungated user's profiling_step changes", async () => {
    setUser({ waitlist_status: null, profiling_step: "role" });
    const { rerender } = renderAt("/dashboard/develop");
    expect(await screen.findByText("protected content")).toBeInTheDocument();

    sessionStorage.setItem("fai_saml_next", "/dashboard/observe");
    setUser({ waitlist_status: null, profiling_step: "done" });
    rerender(guardTree());

    expect(mocks.replace).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("fai_saml_next")).toBe("/dashboard/observe");
  });

  it("re-runs the check when a gated user's profiling_step changes", () => {
    setUser({ waitlist_status: "waitlisted", profiling_step: "building" });
    const { rerender } = renderAt("/dashboard/develop");
    expect(mocks.replace).toHaveBeenLastCalledWith(`${SETUP_ORG}?step=3`);

    setUser({ waitlist_status: "waitlisted", profiling_step: "done" });
    rerender(guardTree());

    expect(mocks.replace).toHaveBeenCalledTimes(2);
    expect(mocks.replace).toHaveBeenLastCalledWith(WAITLIST);
  });

  it("re-runs the check when a gated user is granted with org setup pending", async () => {
    setUser({ waitlist_status: "waitlisted", profiling_step: "done" });
    const { rerender } = renderAt(WAITLIST);
    expect(await screen.findByText("protected content")).toBeInTheDocument();

    setUser({ waitlist_status: "granted", org_setup_pending: true });
    rerender(guardTree());

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(`${SETUP_ORG}?step=2`);
  });

  it("settles a trailing-slash waitlist path with the real router", async () => {
    mocks.realRouter = true;
    setUser({ waitlist_status: "waitlisted", profiling_step: "done" });

    renderAt(`${WAITLIST}/`);

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith(WAITLIST);
    expect(window.location.pathname).toBe(WAITLIST);
  });
});
