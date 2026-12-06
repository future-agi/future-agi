import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { paths } from "src/routes/paths";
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
      user: { onboarding_completed: true, organization_role: "Owner" },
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
    window.history.replaceState({}, "", "/dashboard/develop");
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

  it("opens a stored Falcon AI page on cloud", () => {
    localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");

    renderGuard("cloud");

    expect(mocks.replace).toHaveBeenCalledTimes(1);
    expect(mocks.replace).toHaveBeenCalledWith("/dashboard/falcon-ai");
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });
});
