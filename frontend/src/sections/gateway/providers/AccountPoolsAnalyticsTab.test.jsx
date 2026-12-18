import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ConnectedAccountsPage from "./ConnectedAccountsPage";
import AccountPoolsAnalyticsTab from "./AccountPoolsAnalyticsTab";
import { faTestTheme } from "../__tests__/faTheme";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: api.get,
      post: api.post,
      patch: api.patch,
      delete: api.delete,
    },
  };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../hooks/useGatewayAdmin", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayAdmin: () => ({ canEdit: true, isLoading: false }),
}));

const ACCOUNTS = [
  {
    id: "acc_openai_1",
    provider: "openai",
    label: "Prod OpenAI",
    auth_type: "oauth",
    scope: "workspace_pool",
    status: "active",
    owner_user_id: "usr_1",
    key_fingerprint: "sk-...9f2a",
    strategy: "cache_sticky_balanced",
    quota: {
      headroom_pct: 80,
      utilization_pct: 20,
      rpm_limit: 100,
      rpm_remaining: 80,
      cache_hit_rate_pct: 74,
      cache_read_tokens: 18500,
      sticky_sessions: 3,
    },
  },
];

const ANALYTICS_DATA = {
  source: "live",
  range: "7d",
  scope: "all",
  summary: {
    total_requests: 120,
    total_tokens: 250000,
    cached_tokens: 100000,
    cache_hit_rate: 40.0,
    total_cost_usd: 1.85,
    error_count: 3,
    error_rate: 2.5,
    avg_latency_ms: 410,
    unique_users: 4,
    unique_api_keys: 2,
    active_accounts: 1,
  },
  by_account: [
    {
      account_pool_id: "acc_openai_1",
      label: "Prod OpenAI",
      provider: "openai",
      scope: "workspace_pool",
      requests: 120,
      total_tokens: 250000,
      cached_tokens: 100000,
      cache_hit_rate: 40.0,
      total_cost_usd: 1.85,
      error_count: 3,
      error_rate: 2.5,
      top_model: "gpt-4o",
      last_used_at: "2026-12-09T11:30:00Z",
    },
  ],
  by_user: [
    {
      user_id: "usr_1",
      user_label: "Alice",
      user_email: "alice@example.com",
      requests: 80,
      total_tokens: 160000,
      cached_tokens: 64000,
      cache_hit_rate: 40.0,
      total_cost_usd: 1.2,
      error_count: 1,
      error_rate: 1.25,
      top_account_pool_id: "acc_openai_1",
      top_account_label: "Prod OpenAI",
      top_model: "gpt-4o",
      last_used_at: "2026-12-09T11:30:00Z",
    },
  ],
  by_api_key: [
    {
      api_key_id: "key_prod_1",
      api_key_name: "Backend Service Key",
      key_prefix: "fai_live_ab",
      requests: 120,
      total_tokens: 250000,
      cached_tokens: 100000,
      cache_hit_rate: 40.0,
      total_cost_usd: 1.85,
      error_count: 3,
      error_rate: 2.5,
      top_account_pool_id: "acc_openai_1",
      top_account_label: "Prod OpenAI",
      top_model: "gpt-4o",
      last_used_at: "2026-12-09T11:30:00Z",
    },
  ],
  recent_logs: [
    {
      id: "log_77",
      account_pool_id: "acc_openai_1",
      account_label: "Prod OpenAI",
      model: "gpt-4o",
      user_label: "Alice",
      api_key_name: "Backend Service Key",
      total_tokens: 2400,
      cost_usd: 0.02,
      latency_ms: 350,
      status_code: 200,
      started_at: "2026-12-09T11:30:00Z",
    },
  ],
};

function renderWithProviders(ui, initialEntry = "/dashboard/gateway/accounts") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <QueryClientProvider client={client}>
          <ThemeProvider theme={faTestTheme("light")}>{ui}</ThemeProvider>
        </QueryClientProvider>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

describe("ConnectedAccountsPage & AccountPoolsAnalyticsTab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.get.mockImplementation((url) => {
      if (url.startsWith("/agentcc/account-pools/analytics")) {
        return Promise.resolve({ data: ANALYTICS_DATA });
      }
      if (url.endsWith("/models")) {
        return Promise.resolve({ data: { models: [] } });
      }
      return Promise.resolve({
        data: {
          accounts: ACCOUNTS,
          policy: {
            strategy: "cache_sticky_balanced",
            managed_prompt_caching: true,
            soft_balance_cap_pct: 80,
          },
          health: { total_accounts: 1, active_accounts: 1 },
        },
      });
    });
  });

  it("jumps from per-account Usage & Logs button straight to Usage & Logs pre-filtered to that account", async () => {
    renderWithProviders(<ConnectedAccountsPage />);

    expect(await screen.findByText("Prod OpenAI")).toBeInTheDocument();
    const usageBtn = screen.getByTestId("pool-usage-btn-acc_openai_1");
    await userEvent.click(usageBtn);

    expect(
      await screen.findByTestId("account-pools-analytics-tab"),
    ).toBeInTheDocument();

    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(
        expect.stringContaining("/agentcc/account-pools/analytics"),
        expect.objectContaining({
          params: {
            range: "7d",
            scope: "all",
            account_pool_id: "acc_openai_1",
          },
        }),
      ),
    );

    // Direct Open in Gateway Logs link carries account_pool_id
    expect(
      screen.getByTestId("account-analytics-open-logs-link"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_openai_1",
    );
  });

  it("renders 4 KPIs, attribution sub-tabs, and View Logs links with exact attribution params", async () => {
    renderWithProviders(
      <ConnectedAccountsPage />,
      "/dashboard/gateway/accounts?tab=usage",
    );

    expect(
      await screen.findByTestId("account-analytics-kpi-strip"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("account-analytics-kpi-requests"),
    ).toHaveTextContent("120");
    expect(
      screen.getByTestId("account-analytics-kpi-tokens"),
    ).toHaveTextContent("250.0K");
    expect(screen.getByTestId("account-analytics-kpi-cost")).toHaveTextContent(
      "$1.85",
    );
    expect(
      screen.getByTestId("account-analytics-kpi-actors"),
    ).toHaveTextContent("4 users · 2 keys");

    // By User tab (default)
    expect(
      screen.getByTestId("account-analytics-view-logs-user-usr_1"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_openai_1&user_id=usr_1",
    );

    // By API Key tab
    await userEvent.click(
      screen.getByTestId("account-analytics-subtab-api_key"),
    );
    expect(
      screen.getByTestId("account-analytics-view-logs-api_key-key_prod_1"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_openai_1&api_key_id=key_prod_1",
    );

    // By Account tab
    await userEvent.click(
      screen.getByTestId("account-analytics-subtab-account"),
    );
    expect(
      screen.getByTestId("account-analytics-view-logs-account-acc_openai_1"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_openai_1",
    );

    // Recent Logs tab
    await userEvent.click(
      screen.getByTestId("account-analytics-subtab-recent"),
    );
    expect(
      screen.getByTestId("account-analytics-recent-view-log_77"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_openai_1&log=log_77",
    );

    // Range & scope filter refetch
    await userEvent.click(screen.getByTestId("account-analytics-range-30d"));
    await userEvent.click(
      screen.getByTestId("account-analytics-scope-workspace"),
    );
    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(
        expect.stringContaining("/agentcc/account-pools/analytics"),
        expect.objectContaining({
          params: { range: "30d", scope: "workspace" },
        }),
      ),
    );
  });

  it("shows honest empty state with zero fake numbers when no requests routed", async () => {
    api.get.mockImplementation((url) => {
      if (url.startsWith("/agentcc/account-pools/analytics")) {
        return Promise.resolve({
          data: {
            source: "live",
            range: "7d",
            scope: "all",
            summary: {
              total_requests: 0,
              total_tokens: 0,
              cached_tokens: 0,
              cache_hit_rate: 0,
              total_cost_usd: 0,
              error_count: 0,
              error_rate: 0,
              avg_latency_ms: 0,
              unique_users: 0,
              unique_api_keys: 0,
              active_accounts: 0,
            },
            by_account: [],
            by_user: [],
            by_api_key: [],
            recent_logs: [],
          },
        });
      }
      return Promise.resolve({ data: { accounts: [] } });
    });

    renderWithProviders(<AccountPoolsAnalyticsTab />);

    expect(
      await screen.findByTestId("account-analytics-empty"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("account-analytics-kpi-requests"),
    ).toHaveTextContent("0");
  });

  it("shows error alert with retry when analytics fails", async () => {
    api.get.mockImplementation((url) => {
      if (url.startsWith("/agentcc/account-pools/analytics")) {
        return Promise.reject(new Error("Gateway unreachable"));
      }
      return Promise.resolve({ data: { accounts: [] } });
    });

    renderWithProviders(<AccountPoolsAnalyticsTab />);

    expect(
      await screen.findByTestId("account-analytics-error"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("account-analytics-retry-btn"),
    ).toBeInTheDocument();
  });
});
