import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import KeyDetailDrawer from "./KeyDetailDrawer";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "u" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: 8,
    isReady: true,
    currentOrganizationId: "org-a",
  }),
}));
const keyState = vi.hoisted(() => ({ data: null }));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ data: keyState.data, isError: false }),
  useCreateApiKey: () => ({ mutate: vi.fn() }),
  useRevokeApiKey: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateApiKey: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../analytics/hooks/useAnalyticsOverview", () => ({
  useAnalyticsOverview: () => ({ data: undefined }),
}));
vi.mock("../analytics/hooks/useAnalyticsUsage", () => ({
  useAnalyticsUsage: () => ({ data: undefined }),
}));
vi.mock("react-apexcharts", () => ({ default: () => <div /> }));

describe("KeyDetailDrawer for a key without a name", () => {
  it("is titled Unnamed key, not the generic API key, above its prefix", () => {
    keyState.data = {
      id: "k",
      name: "",
      keyPrefix: "sk-agentcc-2e8b…7f30",
      status: "active",
    };
    render(<KeyDetailDrawer keyId="k" open onClose={vi.fn()} gatewayId="gw" />);
    expect(screen.getByRole("heading", { name: "Unnamed key" })).toBeVisible();
    expect(screen.queryByRole("heading", { name: "API key" })).toBeNull();
    expect(screen.getAllByText("sk-agentcc-2e8b…7f30")[0]).toBeVisible();
  });
});
