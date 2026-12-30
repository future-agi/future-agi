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
const keyState = vi.hoisted(() => ({
  data: null,
  error: null,
  isLoading: false,
  isFetching: false,
  refetch: vi.fn(),
}));
vi.mock("./hooks/useApiKeys", () => ({
  useApiKeyLimits: () => ({ data: undefined, refetch: vi.fn() }),
  useApiKeyDetail: () => ({ ...keyState, isError: Boolean(keyState.error) }),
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
  keyState.error = null;
  keyState.isFetching = false;
  keyState.data = { id: "k", name: "Key", status: "active" };
});

describe("KeyDetailDrawer r5g2", () => {
  it.each([
    ["pending", "Pending"],
    ["failed", "Failed"],
  ])("shows %s as a chip label, never the raw enum", (status, label) => {
    keyState.data = { id: "k", name: "Key", status };
    show();
    expect(screen.getByText(label)).toBeVisible();
    expect(screen.queryByText(status)).toBeNull();
  });

  it("says Try again on the read error action", () => {
    keyState.data = undefined;
    keyState.error = { statusCode: 500 };
    show();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("does not print metadata as a JSON block or show reserved names", () => {
    keyState.data = {
      id: "k",
      name: "Key",
      status: "active",
      metadata: {
        org_id: "org-1",
        team: "team-secret-id",
        rate_limit_rpm: 60,
        log_content: "metadata_only",
      },
    };
    const { container } = show();
    // The only code block is the self-check command, never the metadata.
    for (const pre of container.ownerDocument.querySelectorAll("pre")) {
      expect(pre.textContent).not.toMatch(/org_id|log_content|rate_limit/);
    }
    expect(screen.queryByText(/team-secret-id/)).toBeNull();
    expect(screen.queryByText(/rate_limit_rpm/)).toBeNull();
    expect(screen.getByText("Rate limit (requests per minute)")).toBeVisible();
    expect(screen.getByText("60 (not enforced)")).toBeVisible();
  });

  it("says of each limit whether the gateway holds the key to it", () => {
    keyState.data = {
      id: "k",
      name: "Key",
      status: "active",
      metadata: {
        rate_limit_rpm: "60",
        rate_limit_tpm: "5000",
        rate_limits_enforced: "rate_limit_rpm",
      },
    };
    show();
    expect(screen.getByText("60")).toBeVisible();
    expect(screen.getByText("5000 (not enforced)")).toBeVisible();
    expect(screen.queryByText(/enforced$/i)).toBeNull();
    expect(screen.queryByText("rate_limit_rpm")).toBeNull();
  });
});
