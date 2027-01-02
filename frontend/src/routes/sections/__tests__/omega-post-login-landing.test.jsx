import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, Navigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import PostLoginLanding from "src/sections/omega/shell/PostLoginLanding";
import {
  PRODUCT,
  readLastProduct,
  rememberLastProductForPath,
  writeLastProduct,
} from "src/sections/omega/shell/products";

const mockFlag = vi.hoisted(() => ({ enabled: true }));
const mockOrg = vi.hoisted(() => ({ orgLevel: 1, isReady: true }));
const mockWorkspace = vi.hoisted(() => ({
  wsLevel: 1,
  currentWorkspaceId: "ws-1",
  currentWorkspaceRole: "Viewer",
  isReady: true,
}));
const mockAuth = vi.hoisted(() => ({
  user: { id: "user-1" },
  authenticated: true,
  loading: false,
}));
const mockCapabilities = vi.hoisted(() => ({
  data: { features: { omega_console: { allowed: true } } },
  isLoading: false,
  isError: false,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuth,
}));

vi.mock("src/sections/omega/shell/flags", () => ({
  OMEGA_SWITCH: Object.freeze({ ON: "on", OFF: "off", AUTO: "auto" }),
  isOmegaConsoleEnabled: () => mockFlag.enabled,
  omegaConsoleSwitch: () => (mockFlag.enabled ? "on" : "off"),
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => mockOrg,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockWorkspace,
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
  useCapabilities: () => mockCapabilities,
}));

vi.mock("@tanstack/react-query", async (orig) => {
  const actual = await orig();
  // useOmegaProducts reads the deployments list state from the query cache.
  const queryClient = new actual.QueryClient();
  return {
    ...actual,
    useQueryClient: () => queryClient,
    useQuery: () => ({
      data: { mode: "ee" },
      isLoading: false,
      isSuccess: true,
    }),
  };
});

import { usePostLoginPath } from "src/hooks/useDeploymentMode";

function SignInRedirectProbe() {
  const target = usePostLoginPath();
  return <Navigate to={target} replace />;
}

function renderFlow(initialPath = "/") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <Routes>
        <Route path="/" element={<SignInRedirectProbe />} />
        <Route path="/dashboard/home" element={<PostLoginLanding />} />
        <Route
          path="/dashboard/falcon-ai"
          element={<div data-testid="future-agi-landing">Future AGI</div>}
        />
        <Route
          path="/dashboard/gateway"
          element={<div data-testid="gateway-landing">AI Gateway</div>}
        />
        <Route
          path="/dashboard/observe"
          element={<div data-testid="observe-landing">Observe</div>}
        />
        <Route
          path="/dashboard/console/chat"
          element={<div data-testid="console-chat-landing">Console Chat</div>}
        />
        <Route
          path="/dashboard/console/*"
          element={<div data-testid="console-landing">Console</div>}
        />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Post-login and root landing with remembered product section", () => {
  beforeEach(() => {
    localStorage.clear();
    mockFlag.enabled = true;
    mockAuth.user = { id: "user-1" };
    mockAuth.authenticated = true;
    mockAuth.loading = false;
    mockOrg.orgLevel = 3;
    mockOrg.isReady = true;
    mockWorkspace.wsLevel = 3;
    mockWorkspace.currentWorkspaceRole = "Member";
    mockWorkspace.isReady = true;
    mockCapabilities.data = { features: { omega_console: { allowed: true } } };
    mockCapabilities.isLoading = false;
    mockCapabilities.isError = false;
  });

  it("defaults to Future AGI on first visit even when Omega Console is admitted for a Member", () => {
    renderFlow("/");

    expect(paths.dashboard.omegaLanding).toBe("/dashboard/home");
    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
  });

  it("reopens Future AGI when Future AGI was the last-opened section", () => {
    writeLastProduct("user-1", PRODUCT.FUTURE_AGI);
    renderFlow("/");

    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
  });

  it("reopens AI Gateway when AI Gateway was the last-opened section", () => {
    writeLastProduct("user-1", PRODUCT.AI_GATEWAY);
    renderFlow("/");

    expect(screen.getByTestId("gateway-landing")).toBeInTheDocument();
  });

  it("routes a remembered Omega Console Member through /dashboard/home to /dashboard/console/chat", () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    renderFlow("/");

    expect(screen.getByTestId("console-chat-landing")).toBeInTheDocument();
  });

  it("routes a Workspace Viewer with remembered Omega Console through /dashboard/home to /dashboard/observe", () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    mockOrg.orgLevel = 1;
    mockWorkspace.wsLevel = 1;
    mockWorkspace.currentWorkspaceRole = "Viewer";

    renderFlow("/");

    expect(screen.getByTestId("observe-landing")).toBeInTheDocument();
  });

  it("fails closed to Future AGI when remembered Omega Console is paused, hidden, unavailable, or disabled", () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);

    mockCapabilities.data = {
      features: {
        omega_console: { allowed: false, reason_code: "PRODUCT_PAUSED" },
      },
    };
    const pausedView = renderFlow("/");
    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
    pausedView.unmount();

    mockCapabilities.data = { features: {} };
    const hiddenView = renderFlow("/");
    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
    hiddenView.unmount();

    mockCapabilities.isError = true;
    const errorView = renderFlow("/");
    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
    errorView.unmount();

    mockCapabilities.isError = false;
    mockCapabilities.data = { features: { omega_console: { allowed: true } } };
    mockFlag.enabled = false;
    renderFlow("/");
    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
  });

  it("keeps explicit redirectUrl ahead of any remembered product section", () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    localStorage.setItem("redirectUrl", "/dashboard/observe");

    renderFlow("/");

    expect(screen.getByTestId("observe-landing")).toBeInTheDocument();
  });

  it("isolates remembered product sections between two users on the same browser", () => {
    writeLastProduct("user-a", PRODUCT.OMEGA_CONSOLE);
    writeLastProduct("user-b", PRODUCT.AI_GATEWAY);

    mockAuth.user = { id: "user-a" };
    const viewA = renderFlow("/");
    expect(screen.getByTestId("console-chat-landing")).toBeInTheDocument();
    viewA.unmount();

    mockAuth.user = { id: "user-b" };
    const viewB = renderFlow("/");
    expect(screen.getByTestId("gateway-landing")).toBeInTheDocument();
    viewB.unmount();

    mockAuth.user = { id: "user-c" };
    renderFlow("/");
    expect(screen.getByTestId("future-agi-landing")).toBeInTheDocument();
  });

  it("never lets transient /dashboard/home overwrite the stored section", () => {
    writeLastProduct("user-1", PRODUCT.OMEGA_CONSOLE);
    rememberLastProductForPath("user-1", "/dashboard/home");
    expect(readLastProduct("user-1")).toBe(PRODUCT.OMEGA_CONSOLE);

    renderFlow("/dashboard/home");
    expect(screen.getByTestId("console-chat-landing")).toBeInTheDocument();
    expect(readLastProduct("user-1")).toBe(PRODUCT.OMEGA_CONSOLE);
  });
});
