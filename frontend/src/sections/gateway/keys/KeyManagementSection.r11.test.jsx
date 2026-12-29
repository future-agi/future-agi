import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import {
  fireEvent,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { renderPage } from "../guardrails/__tests__/helpers";
import KeyManagementSection from "./KeyManagementSection";

const fixture = vi.hoisted(() => ({
  snackbar: vi.fn(),
  reset: vi.fn(),
  rows: [],
  reply: {},
}));
const original = {
  id: "old-row",
  name: "Rotation fixture",
  user: "actor",
  organization: "org-a",
  status: "active",
};
const replacement = { ...original, id: "new-row" };
const sample = "rotation-example-only";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    currentOrganizationId: "org-a",
    isReady: true,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    currentWorkspaceRole: "workspace_member",
    isReady: true,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "actor" } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: fixture.snackbar }));
vi.mock(
  "ag-grid-react",
  async () => await import("../providers/__tests__/grid-mock"),
);
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("./KeyDetailDrawer", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("./EditKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({}),
}));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({}),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: fixture.rows, isLoading: false, isError: false }),
  useRevokeApiKey: () => ({ isPending: false }),
  useSyncApiKeys: () => ({ isPending: false }),
  useRotateApiKey: () => ({
    isPending: false,
    reset: fixture.reset,
    mutate: (_, { onSuccess }) =>
      onSuccess({
        created: replacement,
        secret: sample,
        expiryCopied: true,
        ...fixture.reply,
      }),
  }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  fixture.rows = [original];
});

it.each([
  {
    state: "confirmed",
    reply: { oldRevoked: true, gatewayRevoked: true },
    status: "The gateway confirmed revocation of the old key.",
    variant: "success",
  },
  {
    state: "local only",
    reply: { oldRevoked: true, gatewayRevoked: false },
    status:
      "The console marked the old key revoked, but it may still work; switch your apps to the new key.",
    variant: "warning",
  },
  {
    state: "requested",
    reply: { oldRevoked: false, gatewayRevoked: false },
    status:
      "Revocation was requested but not confirmed; use the new key and revoke the old one if needed.",
    variant: "warning",
  },
])(
  "returns focus and announces the $state result after the original row is replaced",
  async ({ reply, status, variant }) => {
    fixture.reply = reply;
    const user = userEvent.setup();
    const { rerender } = renderPage(<KeyManagementSection />);
    const originalTrigger = screen.getByRole("button", {
      name: "Actions for Rotation fixture",
    });
    await user.click(originalTrigger);
    await user.click(screen.getByRole("menuitem", { name: "Rotate" }));
    const confirm = screen.getByRole("dialog", {
      name: "Rotate Rotation fixture?",
    });
    await user.click(
      within(confirm).getByRole("button", { name: "Rotate key" }),
    );
    const reveal = screen.getByRole("dialog", { name: "Copy your new key" });

    // Simulate the post-rotation list refresh replacing the original row.
    fixture.rows = [replacement];
    rerender(<KeyManagementSection />);
    expect(originalTrigger).not.toBeInTheDocument();
    expect(fixture.snackbar).not.toHaveBeenCalled();
    fireEvent.click(within(reveal).getByRole("button", { name: "Done" }));
    expect(screen.queryByText(sample)).not.toBeInTheDocument();
    expect(fixture.reset).toHaveBeenCalledOnce();
    await waitFor(() => {
      expect(
        screen.queryByRole("dialog", { name: "Copy your new key" }),
      ).not.toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Create key" })).toHaveFocus();
      expect(fixture.snackbar).toHaveBeenCalledExactlyOnceWith(
        `New key created. ${status}`,
        { variant },
      );
    });
  },
);
