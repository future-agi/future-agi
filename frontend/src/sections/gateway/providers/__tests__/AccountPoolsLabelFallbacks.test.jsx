import React from "react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "@mui/material/styles";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import AccountPoolsPanel from "../AccountPoolsPanel";
import AccountPoolsAnalyticsTab from "../AccountPoolsAnalyticsTab";
import { faTestTheme } from "../../__tests__/faTheme";

const mockPoolsHook = vi.fn();
const mockAnalyticsHook = vi.fn();
vi.mock("../hooks/useAccountPools", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAccountPools: (...args) => mockPoolsHook(...args),
    useAccountPoolModels: () => ({ data: { models: [] }, isLoading: false }),
    useUpdatePoolAccount: () => ({ mutate: vi.fn(), isPending: false }),
    useDeletePoolAccount: () => ({ mutate: vi.fn(), isPending: false }),
    useUpdatePoolPolicy: () => ({ mutate: vi.fn(), isPending: false }),
    useRefreshPoolModels: () => ({ mutate: vi.fn(), isPending: false }),
    useRefreshPoolAccount: () => ({ mutate: vi.fn(), isPending: false }),
  };
});

vi.mock("../hooks/useAccountPoolAnalytics", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAccountPoolAnalytics: (...args) => mockAnalyticsHook(...args),
  };
});

function renderWithProviders(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <ThemeProvider theme={faTestTheme("light")}>{ui}</ThemeProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("Connected Accounts label fallbacks", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("AccountPoolsPanel never renders raw account pool ids when label is missing", () => {
    mockPoolsHook.mockReturnValue({
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      data: {
        accounts: [
          {
            id: "pool_raw_9f8e7d6c",
            label: "",
            provider: "openai-codex",
            auth_type: "oauth",
            scope: "personal",
            owner_user_id: "user_raw_112233",
            owner_name: "",
            owner_email: "",
            paused: false,
            status: "active",
          },
          {
            id: "pool_named_1a2b",
            label: "Team Codex",
            provider: "openai-codex",
            auth_type: "oauth",
            scope: "workspace_pool",
            owner_user_id: "user_raw_445566",
            owner_name: "Alice Doe",
            owner_email: "alice@example.test",
            paused: false,
            status: "active",
          },
        ],
        policy: { strategy: "cache_sticky_balanced", fallback_to_byok: true },
        health: { total_accounts: 2, active_accounts: 2 },
      },
    });

    const { container } = renderWithProviders(<AccountPoolsPanel canEdit />);

    expect(
      screen.getAllByText("Personal subscription").length > 0,
    ).toBeTruthy();
    expect(screen.getByText("Team Codex")).toBeTruthy();
    expect(screen.getByText("Alice Doe")).toBeTruthy();
    expect(screen.getByText("alice@example.test")).toBeTruthy();
    expect(container.textContent).not.toContain("pool_raw_9f8e7d6c");
    expect(container.textContent).not.toContain("pool_named_1a2b");
    expect(container.textContent).not.toContain("user_raw_112233");
    expect(container.textContent).not.toContain("user_raw_445566");
  });

  it("AccountPoolsAnalyticsTab never renders raw pool, user, or api key ids when labels are missing", () => {
    mockPoolsHook.mockReturnValue({
      isLoading: false,
      data: { accounts: [] },
    });
    mockAnalyticsHook.mockReturnValue({
      isLoading: false,
      error: null,
      refetch: vi.fn(),
      // The answer of futureagi/agentcc/views/account_pool_analytics.py for an
      // account, user and key it finds no name for. The recent log's user and
      // key have no by_user or by_api_key row.
      data: {
        range: "7d",
        scope: "all",
        summary: {
          total_requests: 5,
          total_tokens: 1200,
          cached_tokens: 0,
          total_cost_usd: 0.0125,
          error_count: 0,
          error_rate_pct: 0,
          avg_latency_ms: 120,
          unique_users: 1,
          unique_api_keys: 1,
        },
        by_account: [
          {
            account_pool_id: "pool_raw_abc123",
            label: "Connected account",
            provider: "openai",
            scope: "workspace",
            requests: 5,
            tokens: 1200,
            cost_usd: 0.0125,
            error_rate_pct: 0,
            top_model: "",
          },
        ],
        by_user: [
          {
            user_id: "usr_raw_998877",
            email: "",
            name: "Workspace member",
            requests: 5,
            tokens: 1200,
            cost_usd: 0.0125,
            error_rate_pct: 0,
            account_count: 1,
          },
        ],
        by_api_key: [
          {
            api_key_id: "key_raw_776655",
            name: "API key",
            key_prefix: "",
            requests: 5,
            tokens: 1200,
            cost_usd: 0.0125,
            error_rate_pct: 0,
            account_count: 1,
          },
        ],
        recent_logs: [
          {
            id: "log_1",
            timestamp: "2026-12-09T11:30:00Z",
            account_pool_id: "pool_recent_raw_44",
            account_label: "Connected account",
            provider: "openai",
            model: "gpt-4o-mini",
            user_id: "usr_recent_raw_55",
            api_key_id: "key_recent_raw_66",
            status_code: 200,
            total_tokens: 120,
            cost_usd: 0.001,
            latency_ms: 85,
          },
        ],
      },
    });

    const { container } = renderWithProviders(
      <AccountPoolsAnalyticsTab selectedAccountId="pool_selected_raw_99" />,
    );

    expect(screen.getByText("Workspace member")).toBeTruthy();

    fireEvent.click(screen.getByTestId("account-analytics-subtab-api_key"));
    // Header "API key" plus the row's fallback label.
    expect(screen.getAllByText("API key").length).toBeGreaterThanOrEqual(2);
    expect(container.textContent).not.toContain("key_raw_776655");

    fireEvent.click(screen.getByTestId("account-analytics-subtab-account"));
    expect(container.textContent).not.toContain("pool_raw_abc123");

    fireEvent.click(screen.getByTestId("account-analytics-subtab-recent"));
    expect(screen.getByTestId("account-analytics-table-recent")).toBeTruthy();
    expect(
      screen.getAllByText("Connected account").length,
    ).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("Workspace member · API key")).toBeTruthy();

    const selectButton = screen.getByRole("combobox", {
      name: /^Connected account/,
    });
    fireEvent.mouseDown(selectButton);
    const listboxText = screen.getByRole("listbox").textContent;
    expect(listboxText).not.toContain("pool_raw_abc123");
    expect(listboxText).not.toContain("pool_selected_raw_99");
    expect(listboxText).toContain("Connected account");

    const allText = `${container.textContent}${listboxText}`;
    expect(allText).not.toContain("pool_raw_abc123");
    expect(allText).not.toContain("usr_raw_998877");
    expect(allText).not.toContain("key_raw_776655");
    expect(allText).not.toContain("pool_recent_raw_44");
    expect(allText).not.toContain("usr_recent_raw_55");
    expect(allText).not.toContain("key_recent_raw_66");
    expect(allText).not.toContain("pool_selected_raw_99");
  });
});
