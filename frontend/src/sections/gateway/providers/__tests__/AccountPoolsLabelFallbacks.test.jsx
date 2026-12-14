import React from "react";
import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import AccountPoolsPanel from "../AccountPoolsPanel";
import AccountPoolsAnalyticsTab from "../AccountPoolsAnalyticsTab";

const mockPoolsHook = vi.fn();
const mockPolicyHook = vi.fn();
const mockAnalyticsHook = vi.fn();

vi.mock("../hooks/useAccountPools", () => ({
  default: (...args) => mockPoolsHook(...args),
  extractPoolError: (err, fallback) => err?.message || fallback,
  useRefreshPoolModels: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("../hooks/useAccountPoolPolicy", () => ({
  default: (...args) => mockPolicyHook(...args),
}));
vi.mock("../hooks/useAccountPoolAnalytics", () => ({
  default: (...args) => mockAnalyticsHook(...args),
}));

describe("Connected Accounts label fallbacks", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPolicyHook.mockReturnValue({
      policy: { codex_sharing_allowed: false },
      setCodexSharing: vi.fn(),
    });
  });

  it("AccountPoolsPanel never renders raw account pool ids when label is missing", () => {
    mockPoolsHook.mockReturnValue({
      accounts: [
        {
          id: "pool_raw_9f8e7d6c",
          label: "",
          provider: "openai-codex",
          scope: "personal",
          owner_user_id: "user_raw_112233",
          owner_name: "",
          owner_email: "",
          paused: false,
          needs_reconnect: false,
        },
        {
          id: "pool_named_1a2b",
          label: "Team Codex",
          provider: "openai-codex",
          scope: "workspace",
          owner_user_id: "user_raw_445566",
          owner_name: "Alice Doe",
          owner_email: "alice@example.test",
          paused: false,
          needs_reconnect: false,
        },
      ],
      loading: false,
      error: null,
      startOAuth: vi.fn(),
      togglePaused: vi.fn(),
      updateAccount: vi.fn(),
      saveOAuthClient: vi.fn(),
      refreshOAuth: vi.fn(),
      removeAccount: vi.fn(),
    });

    const { container } = render(<AccountPoolsPanel />);

    expect(screen.getByText("Connected account")).toBeTruthy();
    expect(screen.getByText("Team Codex")).toBeTruthy();
    expect(screen.getByText("Alice Doe")).toBeTruthy();
    expect(container.textContent).not.toContain("pool_raw_9f8e7d6c");
    expect(container.textContent).not.toContain("user_raw_112233");
    expect(container.textContent).not.toContain("user_raw_445566");

    // Opening the Limits dialog for the unlabeled account must also avoid the raw pool id
    const limitsButtons = screen.getAllByRole("button", { name: "Limits" });
    fireEvent.click(limitsButtons[0]);
    expect(screen.getByText("Limits for Connected account")).toBeTruthy();
    expect(document.body.textContent).not.toContain("pool_raw_9f8e7d6c");
  });

  it("AccountPoolsAnalyticsTab never renders raw pool, user, or api key ids when labels are missing", () => {
    mockAnalyticsHook.mockReturnValue({
      loading: false,
      error: null,
      data: {
        summary: {
          total_requests: 5,
          total_tokens: 1200,
          total_cost_usd: 0.0125,
          unique_users: 1,
          unique_api_keys: 1,
        },
        by_account: [
          {
            account_pool_id: "pool_raw_abc123",
            label: "",
            provider: "anthropic",
            requests: 5,
            tokens: 1200,
            cost_usd: 0.0125,
          },
        ],
        by_user: [
          {
            user_id: "usr_raw_998877",
            email: "",
            name: "",
            requests: 5,
            tokens: 1200,
            cost_usd: 0.0125,
          },
        ],
        by_api_key: [
          {
            api_key_id: "key_raw_776655",
            name: "",
            key_prefix: "",
            requests: 5,
            tokens: 1200,
            cost_usd: 0.0125,
          },
        ],
      },
    });

    const { container } = render(<AccountPoolsAnalyticsTab />);

    expect(screen.getByText("Connected account")).toBeTruthy();
    expect(screen.getByText("Workspace member")).toBeTruthy();
    expect(screen.getByText("API key")).toBeTruthy();
    expect(container.textContent).not.toContain("pool_raw_abc123");
    expect(container.textContent).not.toContain("usr_raw_998877");
    expect(container.textContent).not.toContain("key_raw_776655");
  });
});
