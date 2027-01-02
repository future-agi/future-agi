import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { paths } from "src/routes/paths";
import { PRODUCT, writeLastProduct } from "src/sections/omega/shell/products";
import AuthGuard from "../auth-guard";

// The guard runs with the real deployment-mode hooks here, so the stored
// value is filtered by usePostLoginPath itself rather than by a mock.
const mocks = vi.hoisted(() => {
  const replace = vi.fn();
  const push = vi.fn();
  return {
    replace,
    router: { replace, push },
    auth: {
      loading: false,
      authenticated: true,
      method: "jwt",
      user: {
        id: "user-1",
        onboarding_completed: true,
        organization_role: "Owner",
      },
      initialize: vi.fn(),
    },
  };
});

vi.mock("src/utils/axios", () => ({
  // Deployment info comes only from the cached response seeded below.
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: { settings: { v2: { deploymentInfo: "/deployment-info/" } } },
}));
vi.mock("src/routes/hooks", () => ({
  useRouter: () => mocks.router,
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
vi.mock("src/components/loading-screen", () => ({
  SplashScreen: () => <div>loading</div>,
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  ROLES: { WORKSPACE_VIEWER: "workspace_viewer" },
}));

function renderGuard(mode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // A cached deployment-info response, as the app holds after the probe.
  client.setQueryData(["deployment-info"], { data: { result: { mode } } });
  render(
    <QueryClientProvider client={client}>
      <AuthGuard>
        <div>protected content</div>
      </AuthGuard>
    </QueryClientProvider>,
  );
}

describe("auth guard first load after sign-in", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    sessionStorage.clear();
    window.history.replaceState({}, "", "/dashboard");
  });

  it.each(["/dashboard/falcon-ai", "/Dashboard/Falcon-AI/abc"])(
    "opens get-started for a stored Falcon AI page on self-hosted (stored=%j)",
    (stored) => {
      localStorage.setItem("redirectUrl", stored);

      renderGuard("oss");

      expect(mocks.replace).toHaveBeenCalledTimes(1);
      expect(mocks.replace).toHaveBeenCalledWith(paths.dashboard.getstarted);
      expect(localStorage.getItem("initial-render")).toBe("done");
      expect(localStorage.getItem("redirectUrl")).toBeNull();
    },
  );

  it("opens another stored page on self-hosted", () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");

    renderGuard("oss");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/observe?tab=runs");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("opens a stored Falcon AI page on cloud", () => {
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");

    renderGuard("cloud");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/falcon-ai");
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("routes social sign-in handoff on /dashboard/develop to the user's remembered AI Gateway section", () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    window.history.replaceState({}, "", "/dashboard/develop");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderGuard("cloud");

    expect(mocks.replace).toHaveBeenCalledWith(paths.dashboard.gateway.root);
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(sessionStorage.getItem("fai_oauth_handoff")).toBeNull();
  });

  it("routes social sign-in handoff on /dashboard/develop through /dashboard/home when Omega Console is remembered and enabled", () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    window.history.replaceState({}, "", "/dashboard/develop");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);

    renderGuard("cloud");

    expect(mocks.replace).toHaveBeenCalledWith(paths.dashboard.omegaLanding);
    expect(localStorage.getItem("initial-render")).toBe("done");
  });

  it("keeps social sign-in handoff on /dashboard/develop on first visit when no section is remembered", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    window.history.replaceState({}, "", "/dashboard/develop");
    sessionStorage.setItem("fai_oauth_handoff", "1");

    renderGuard("cloud");

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("fai_oauth_handoff")).toBeNull();
  });

  it("renders children without hanging when OAuth handoff redirectUrl matches /dashboard/develop", async () => {
    window.history.replaceState({}, "", "/dashboard/develop");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    localStorage.setItem("redirectUrl", "/dashboard/develop");

    renderGuard("cloud");

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(sessionStorage.getItem("fai_oauth_handoff")).toBeNull();
  });

  it("replaces URL and renders children when OAuth handoff lands with ?sso_code=xyz and redirectUrl is /dashboard/develop", async () => {
    window.history.replaceState({}, "", "/dashboard/develop?sso_code=xyz");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    localStorage.setItem("redirectUrl", "/dashboard/develop");

    renderGuard("cloud");

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/develop");
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("replaces URL and renders children when OAuth handoff lands with #sso_code=xyz and redirectUrl is /dashboard/develop", async () => {
    window.history.replaceState({}, "", "/dashboard/develop#sso_code=xyz");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    localStorage.setItem("redirectUrl", "/dashboard/develop");

    renderGuard("cloud");

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/develop");
    expect(localStorage.getItem("initial-render")).toBe("done");
  });

  it("replaces query and renders children without hanging when OAuth handoff redirectUrl changes only query on /dashboard/develop", async () => {
    window.history.replaceState({}, "", "/dashboard/develop");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    localStorage.setItem("redirectUrl", "/dashboard/develop?tab=mine");

    renderGuard("cloud");

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/develop?tab=mine");
    expect(localStorage.getItem("initial-render")).toBe("done");
  });

  it("redirects OAuth handoff from /dashboard/develop to a different stored redirectUrl like /dashboard/observe", () => {
    window.history.replaceState({}, "", "/dashboard/develop");
    sessionStorage.setItem("fai_oauth_handoff", "1");
    localStorage.setItem("redirectUrl", "/dashboard/observe");

    renderGuard("cloud");

    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/observe");
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it("renders children without hanging when OAuth handoff already lands on the user's remembered section", async () => {
    window.history.replaceState({}, "", paths.dashboard.gateway.root);
    sessionStorage.setItem("fai_oauth_handoff", "1");
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);

    renderGuard("cloud");

    expect(await screen.findByText("protected content")).toBeInTheDocument();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(sessionStorage.getItem("fai_oauth_handoff")).toBeNull();
  });
});
