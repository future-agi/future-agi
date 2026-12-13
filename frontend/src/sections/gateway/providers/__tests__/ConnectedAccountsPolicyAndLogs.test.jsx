import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AccountPoolsPanel, {
  BALANCING_STRATEGY_OPTIONS,
} from "../AccountPoolsPanel";
import AccountPoolsAnalyticsTab from "../AccountPoolsAnalyticsTab";

const mockSetStrategy = vi.fn().mockResolvedValue(undefined);
const mockSetCodexSharing = vi.fn().mockResolvedValue(undefined);
let mockPolicy = { strategy: "cache_sticky_balanced" };

vi.mock("../hooks/useAccountPools", () => ({
  default: () => ({
    accounts: [],
    loading: false,
    error: "",
    startOAuth: vi.fn(),
    togglePaused: vi.fn(),
    updateAccount: vi.fn(),
    saveOAuthClient: vi.fn(),
    refreshOAuth: vi.fn(),
    removeAccount: vi.fn(),
  }),
}));

vi.mock("../hooks/useAccountPoolPolicy", () => ({
  default: () => ({
    policy: mockPolicy,
    setCodexSharing: mockSetCodexSharing,
    setStrategy: mockSetStrategy,
  }),
}));

vi.mock("../hooks/useAccountPoolAnalytics", () => ({
  default: () => ({
    loading: false,
    error: "",
    data: {
      summary: { total_requests: 8, total_tokens: 800, total_cost_usd: 0.08, unique_users: 1, unique_api_keys: 1 },
      by_account: [
        { account_pool_id: "acct-a", label: "Account A", provider: "openai", requests: 3, tokens: 300, cost_usd: 0.03 },
        { account_pool_id: "acct-b", label: "Account B", provider: "openai", requests: 5, tokens: 500, cost_usd: 0.05 },
      ],
      by_user: [
        { user_id: "user-1", email: "dev@example.com", requests: 8, tokens: 800, cost_usd: 0.08, top_account_pool_id: "acct-b" },
      ],
      by_api_key: [
        { api_key_id: "key-1", name: "Primary Key", requests: 8, tokens: 800, cost_usd: 0.08, top_account_pool_id: "acct-b" },
      ],
    },
  }),
}));

describe("Connected Accounts balancing policy and aggregate View Logs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPolicy = { strategy: "cache_sticky_balanced" };
  });

  it("displays every one of the 6 server balancing strategies and keeps unknown values visible", () => {
    expect(BALANCING_STRATEGY_OPTIONS.map((o) => o.value)).toEqual([
      "cache_sticky_balanced",
      "least_utilized",
      "priority_fallback",
      "round_robin",
      "prefix_sticky",
      "oauth_first_api_fallback",
    ]);

    for (const opt of BALANCING_STRATEGY_OPTIONS) {
      mockPolicy = { strategy: opt.value };
      const { unmount } = render(<AccountPoolsPanel />);
      expect(screen.getByTestId("account-pool-balancing-select")).toHaveValue(
        opt.value,
      );
      unmount();
    }

    mockPolicy = { strategy: "custom_experimental_strategy" };
    render(<AccountPoolsPanel />);
    expect(screen.getByTestId("account-pool-balancing-select")).toHaveValue(
      "custom_experimental_strategy",
    );
  });

  it("passes aggregate CSV account_pool_id and time range (not top_account) for All Accounts user and key View Logs", () => {
    const onInspectLogs = vi.fn();
    render(<AccountPoolsAnalyticsTab onInspectLogs={onInspectLogs} />);

    fireEvent.click(screen.getByTestId("user-view-logs-user-1"));
    expect(onInspectLogs).toHaveBeenCalledWith({
      accountPoolId: "acct-a,acct-b",
      userId: "user-1",
      range: "7d",
    });

    fireEvent.click(screen.getByTestId("apikey-view-logs-key-1"));
    expect(onInspectLogs).toHaveBeenCalledWith({
      accountPoolId: "acct-a,acct-b",
      apiKeyId: "key-1",
      range: "7d",
    });
  });
});
