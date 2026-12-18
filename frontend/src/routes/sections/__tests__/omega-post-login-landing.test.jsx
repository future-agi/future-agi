import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, Navigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import PostLoginLanding from "src/sections/omega/shell/PostLoginLanding";

const mockFlag = vi.hoisted(() => ({ enabled: true }));
const mockOrg = vi.hoisted(() => ({ orgLevel: 1 }));
const mockWorkspace = vi.hoisted(() => ({
  wsLevel: 1,
  currentWorkspaceId: "ws-1",
  currentWorkspaceRole: "Viewer",
}));

vi.mock("src/sections/omega/shell/flags", () => ({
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
  useCapabilities: () => ({
    data: { features: { omega_console: { allowed: true } } },
    isLoading: false,
    isError: false,
  }),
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

describe("Omega Console post-login landing (Viewer vs Member)", () => {
  beforeEach(() => {
    localStorage.clear();
    mockFlag.enabled = true;
  });

  it("routes sign-in through /dashboard/home and sends a Workspace Viewer to /dashboard/observe", () => {
    mockOrg.orgLevel = 1;
    mockWorkspace.wsLevel = 1;
    mockWorkspace.currentWorkspaceRole = "Viewer";

    render(
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/" element={<SignInRedirectProbe />} />
          <Route path="/dashboard/home" element={<PostLoginLanding />} />
          <Route
            path="/dashboard/observe"
            element={<div data-testid="observe-landing">Observe</div>}
          />
          <Route
            path="/dashboard/console/*"
            element={<div data-testid="console-landing">Console</div>}
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(paths.dashboard.omegaLanding).toBe("/dashboard/home");
    expect(screen.getByTestId("observe-landing")).toBeInTheDocument();
  });

  it("sends a Workspace Member to /dashboard/console/chat", () => {
    mockOrg.orgLevel = 3;
    mockWorkspace.wsLevel = 3;
    mockWorkspace.currentWorkspaceRole = "Member";

    render(
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/" element={<SignInRedirectProbe />} />
          <Route path="/dashboard/home" element={<PostLoginLanding />} />
          <Route
            path="/dashboard/observe"
            element={<div data-testid="observe-landing">Observe</div>}
          />
          <Route
            path="/dashboard/console/chat"
            element={<div data-testid="console-chat-landing">Console Chat</div>}
          />
        </Routes>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("console-chat-landing")).toBeInTheDocument();
  });
});
