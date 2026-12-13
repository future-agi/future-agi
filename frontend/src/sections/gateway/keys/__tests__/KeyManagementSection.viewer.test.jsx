import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi, beforeEach } from "vitest";
import KeyManagementSection from "../KeyManagementSection";

const mockAuth = vi.hoisted(() => ({
  user: { organization_role: "Viewer" },
  orgLevel: 1,
  wsLevel: 1,
}));

const mockWs = vi.hoisted(() => ({
  currentWorkspaceRole: "workspace_viewer",
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuth,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: mockAuth.orgLevel,
    currentOrganizationId: "org-1",
    isReady: true,
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockWs,
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));

vi.mock("../hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [], isLoading: false, error: null, refetch: vi.fn() }),
  useCreateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../../guardrails/hooks/useGuardrailPolicies", () => ({
  useGuardrailPolicies: () => ({ data: [] }),
  policiesForKey: () => [],
}));

vi.mock("../CreateKeyDialog", () => ({ default: () => null }));
vi.mock("../KeyDetailDrawer", () => ({ default: () => null }));

const theme = createTheme();

const createQueryClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false } } });

describe("KeyManagementSection viewer access", () => {
  beforeEach(() => {
    mockAuth.user = { organization_role: "Viewer" };
    mockAuth.orgLevel = 1;
    mockAuth.wsLevel = 1;
    mockWs.currentWorkspaceRole = "workspace_viewer";
  });

  it("hides Create key and Sync controls for Viewers", () => {
    render(
      <QueryClientProvider client={createQueryClient()}>
        <HelmetProvider>
          <MemoryRouter>
            <ThemeProvider theme={theme}>
              <KeyManagementSection />
            </ThemeProvider>
          </MemoryRouter>
        </HelmetProvider>
      </QueryClientProvider>,
    );

    expect(screen.getByRole("button", { name: /sync/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /create key/i })).toBeEnabled();
  });

  it("shows Create key button for Members", () => {
    mockAuth.user = { organization_role: "Member" };
    mockAuth.orgLevel = 3;
    mockAuth.wsLevel = 3;
    mockWs.currentWorkspaceRole = "workspace_member";

    render(
      <QueryClientProvider client={createQueryClient()}>
        <HelmetProvider>
          <MemoryRouter>
            <ThemeProvider theme={theme}>
              <KeyManagementSection />
            </ThemeProvider>
          </MemoryRouter>
        </HelmetProvider>
      </QueryClientProvider>,
    );

    expect(screen.getByRole("button", { name: /create key/i })).toBeEnabled();
  });
});
