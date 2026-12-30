import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, userEvent, within } from "src/utils/test-utils";
import { renderPage } from "../guardrails/__tests__/helpers";
import KeyManagementSection from "./KeyManagementSection";

const fixture = vi.hoisted(() => ({
  result: null,
  error: null,
  snackbar: vi.fn(),
  key: {
    id: "old-row",
    name: "Rotation fixture",
    user: "actor",
    organization: "org-a",
    status: "active",
    allowedModels: [],
    allowedProviders: [],
  },
}));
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
vi.mock("react-apexcharts", () => ({ default: () => null }));
vi.mock("../providers/ui/CreditBalanceChip", () => ({ default: () => null }));
vi.mock("./CreateKeyDialog", () => ({ default: () => null }));
vi.mock("./EditKeyDialog", () => ({ default: () => null }));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "fixture-gateway" }),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [fixture.key], isLoading: false, isError: false }),
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: fixture.key, isLoading: false }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useSyncApiKeys: () => ({ mutate: vi.fn(), isPending: false }),
  useRotateApiKey: () => ({
    isPending: false,
    reset: vi.fn(),
    mutate: (_, callbacks) =>
      fixture.error
        ? callbacks.onError(fixture.error)
        : callbacks.onSuccess(fixture.result),
  }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined, isError: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined, isError: false }),
}));

beforeEach(() => {
  vi.clearAllMocks();
  fixture.error = null;
});

describe("KeyManagementSection (r6b)", () => {
  it.each(["", "Fixture failure"])(
    "says Try again, not retry, when a rotation cannot be confirmed (%s)",
    async (message) => {
      fixture.error = new Error(message);
      const user = userEvent.setup();
      renderPage(<KeyManagementSection />);
      await user.click(
        screen.getByRole("button", { name: "Actions for Rotation fixture" }),
      );
      await user.click(screen.getByRole("menuitem", { name: "Rotate" }));
      const confirm = await screen.findByRole("dialog", {
        name: "Rotate Rotation fixture?",
      });
      await user.click(
        within(confirm).getByRole("button", { name: "Rotate key" }),
      );
      expect(fixture.snackbar).toHaveBeenCalledTimes(1);
      const [text] = fixture.snackbar.mock.calls[0];
      expect(text).not.toMatch(/\bretr(y|ying|ied)\b/i);
      expect(text).toBe(
        `Rotation could not be confirmed: ${message || "the new key could not be retrieved"}. Check the key list before you try again.`,
      );
    },
  );
});
