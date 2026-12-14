import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, screen } from "src/utils/test-utils";

import GatewaySettingsSection from "../../../settings/GatewaySettingsSection";
import { GATEWAY_ADMIN_NOTICE } from "../../../constants/gatewayAdmin";
import { expectAdminOnly, expectEditable } from "../../../testing/adminOnly";

// Gateway settings as a Member or a Viewer: the reason they cannot change
// it is a visible line under the title, and Health check and Reload config
// stay disabled with their "Owner or Admin only" name.

const state = vi.hoisted(() => ({ role: "Member" }));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    useParams: () => ({ tab: undefined }),
    useSearchParams: () => [new URLSearchParams(""), vi.fn()],
  };
});

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const LEVELS = { Owner: 15, Admin: 8, Member: 3, Viewer: 1 };
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: LEVELS[state.role] }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: null }),
}));

vi.mock("src/sections/gateway/utils/useCentralBillingCompat", () => ({
  useCentralBilling: () => ({
    credits: null,
    creditsAvailable: false,
    visible: true,
    isLoading: false,
  }),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: state.role },
    role: state.role,
  }),
}));

vi.mock("@tanstack/react-query", async () => {
  const actual = await vi.importActual("@tanstack/react-query");
  return {
    ...actual,
    useQueryClient: () => ({ invalidateQueries: vi.fn() }),
    useMutation: () => ({ isPending: false, mutate: vi.fn() }),
  };
});

vi.mock("../../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: { version: 1, providers: [] },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
  useReloadConfig: () => ({ isPending: false, mutate: vi.fn() }),
}));

vi.mock("../../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: "default",
    isLoading: false,
    gateway: {
      id: "default",
      name: "Agent Command Center Gateway",
      baseUrl: "http://localhost:28490/v1",
      status: "healthy",
      providerCount: 2,
      modelCount: 7,
      lastHealthCheck: null,
    },
  }),
}));

vi.mock("../../../settings/OrgConfigSection", () => ({
  default: () => <div>Org config section</div>,
}));
vi.mock("../../../settings/EmailAlertsCard", () => ({
  default: () => <div>Email alerts card</div>,
}));
vi.mock("../../../settings/hooks/useBatchJobs", () => ({
  useSubmitBatch: () => ({ mutate: vi.fn(), isPending: false }),
  useBatchStatus: () => ({ data: null, isLoading: false }),
  useCancelBatch: () => ({ mutate: vi.fn(), isPending: false }),
}));

// The frame loads the notice on demand: wait for it, so a page that shows
// no line has rendered it, not merely not yet.
const renderPage = async () => {
  render(
    <HelmetProvider>
      <GatewaySettingsSection />
    </HelmetProvider>,
  );
  await act(async () => {
    await import("../../GatewayAdminNotice");
  });
};

beforeEach(() => {
  state.role = "Member";
});

describe("Gateway settings reason line", () => {
  it.each(["Member", "Viewer"])(
    "shows a %s the reason once while its actions stay disabled",
    async (role) => {
      state.role = role;
      await renderPage();
      expect(screen.getAllByText(GATEWAY_ADMIN_NOTICE)).toHaveLength(1);
      expectAdminOnly(screen.getByRole("button", { name: "Health check" }));
      expectAdminOnly(screen.getByRole("button", { name: "Reload config" }));
    },
  );

  it.each(["Owner", "Admin"])("shows an %s no reason line", async (role) => {
    state.role = role;
    await renderPage();
    expect(screen.queryByText(GATEWAY_ADMIN_NOTICE)).toBeNull();
    expectEditable(screen.getByRole("button", { name: "Reload config" }));
  });
});
