import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi, beforeEach } from "vitest";
import KeyManagementSection from "../KeyManagementSection";
import { GATEWAY_VIEWER_KEY_REASON } from "../../constants/gatewayAdmin";

const mockAuth = vi.hoisted(() => ({
  user: { organization_role: "Viewer" },
  orgLevel: 1,
  wsLevel: 1,
}));

const mockWs = vi.hoisted(() => ({
  currentWorkspaceRole: "workspace_viewer",
}));

const mockKeys = vi.hoisted(() => ({ data: [] }));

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
  useApiKeys: () => ({
    data: mockKeys.data,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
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
    mockKeys.data = [];
  });

  const renderPage = () =>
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

  it("offers a Viewer no Create key on an empty list, and says why", () => {
    renderPage();

    expect(screen.getByRole("button", { name: /sync/i })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /create key/i })).toBeNull();
    expect(screen.getByTestId("gateway-keys-viewer-reason")).toHaveTextContent(
      GATEWAY_VIEWER_KEY_REASON,
    );
  });

  it("disables a Viewer's Create key when keys exist, and says why", () => {
    mockKeys.data = [
      {
        id: "k1",
        name: "prod key",
        status: "active",
        owner: "Owner",
        user: "owner-user",
        organization: "org-1",
        allowedModels: [],
        allowedProviders: [],
      },
    ];
    renderPage();

    const create = screen.getByRole("button", { name: /create key/i });
    expect(create).toBeDisabled();
    expect(
      create.closest(`[aria-label="${GATEWAY_VIEWER_KEY_REASON}"]`),
    ).not.toBeNull();
    expect(screen.getByTestId("gateway-keys-viewer-reason")).toHaveTextContent(
      GATEWAY_VIEWER_KEY_REASON,
    );
  });

  it("shows Create key button for Members", () => {
    mockAuth.user = { organization_role: "Member" };
    mockAuth.orgLevel = 3;
    mockAuth.wsLevel = 3;
    mockWs.currentWorkspaceRole = "workspace_member";

    renderPage();

    expect(screen.getByRole("button", { name: /create key/i })).toBeEnabled();
    expect(screen.queryByTestId("gateway-keys-viewer-reason")).toBeNull();
  });
});
