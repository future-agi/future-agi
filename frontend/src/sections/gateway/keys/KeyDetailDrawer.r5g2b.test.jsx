import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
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

const show = () =>
  render(<KeyDetailDrawer keyId="k" open onClose={vi.fn()} gatewayId="gw" />);

beforeEach(() => {
  keyState.data = { id: "k", name: "Key", status: "active" };
});

describe("KeyDetailDrawer metadata (r5g2b)", () => {
  it("drops id-like values and id-named settings", () => {
    keyState.data.metadata = {
      project_ref: "3f2b8c1e-9a4d-4e7b-8c11-0a1b2c3d4e5f",
      trace_token: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      parent_id: "something",
      rate_limit_rpm: 60,
    };
    show();
    expect(screen.queryByText(/3f2b8c1e/)).toBeNull();
    expect(screen.queryByText(/0123456789abcdef/)).toBeNull();
    expect(screen.queryByText("something")).toBeNull();
    expect(screen.getByText("60 (not enforced)")).toBeVisible();
  });

  it("keeps two settings whose names read the same apart", () => {
    keyState.data.metadata = { cost_center: "A1", "cost-center": "B2" };
    show();
    expect(screen.getByText("A1")).toBeVisible();
    expect(screen.getByText("B2")).toBeVisible();
    const labels = screen
      .getAllByText(/^Cost center/)
      .map((node) => node.textContent);
    expect(new Set(labels).size).toBe(2);
  });
});
