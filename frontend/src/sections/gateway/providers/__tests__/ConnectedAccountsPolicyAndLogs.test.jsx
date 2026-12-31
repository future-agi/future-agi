import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AccountPoolsPanel from "../AccountPoolsPanel";
import AccountPoolsAnalyticsTab from "../AccountPoolsAnalyticsTab";
import ConnectedAccountsPage from "../ConnectedAccountsPage";
import { faTestTheme } from "../../__tests__/faTheme";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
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
      put: api.put,
      patch: api.patch,
      delete: api.delete,
    },
  };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../../hooks/useGatewayAdmin", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayAdmin: () => ({ canEdit: true, isLoading: false }),
}));

const ACCOUNTS = [
  {
    id: "acct-a",
    provider: "anthropic",
    label: "Team Claude",
    auth_type: "oauth2",
    scope: "workspace_pool",
    status: "active",
    owner_user_id: "user-1",
    strategy: "cache_sticky_balanced",
    quota: { headroom_pct: 80, utilization_pct: 20 },
  },
];

// As futureagi/agentcc/views/account_pool_analytics.py answers: a user's or
// key's row says how many accounts it used, not which.
const USAGE = {
  tokens: 100,
  cached_tokens: 0,
  cost_usd: 0.01,
  error_count: 0,
  error_rate_pct: 0,
  last_used_at: "2026-10-20T09:32:45Z",
};
const ANALYTICS_DATA = {
  range: "7d",
  scope: "all",
  summary: {
    total_requests: 9,
    total_tokens: 900,
    cached_tokens: 0,
    total_cost_usd: 0.09,
    error_count: 0,
    error_rate_pct: 0,
    avg_latency_ms: 120,
    unique_users: 2,
    unique_api_keys: 1,
    active_accounts: 2,
  },
  by_account: [
    {
      ...USAGE,
      account_pool_id: "acct-b",
      label: "Account B",
      provider: "openai",
      scope: "workspace_pool",
      requests: 6,
      top_model: "gpt-4o",
    },
    {
      ...USAGE,
      account_pool_id: "acct-a",
      label: "Account A",
      provider: "openai",
      scope: "workspace_pool",
      requests: 3,
      top_model: "gpt-4o",
    },
  ],
  by_user: [
    {
      ...USAGE,
      user_id: "user-1",
      email: "dev@example.com",
      name: "Dev",
      requests: 5,
      account_count: 2,
    },
    {
      ...USAGE,
      user_id: "user-2",
      email: "ops@example.com",
      name: "Ops",
      requests: 3,
      account_count: 1,
    },
    {
      ...USAGE,
      user_id: "unattributed",
      email: "",
      name: "Unattributed",
      requests: 1,
      account_count: 1,
    },
  ],
  by_api_key: [
    {
      ...USAGE,
      api_key_id: "key-1",
      name: "Primary Key",
      key_prefix: "fai_live_ab",
      requests: 9,
      account_count: 2,
    },
  ],
  recent_logs: [],
};

let mockStrategy = "cache_sticky_balanced";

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

function logsParams(testId) {
  const href = screen.getByTestId(testId).getAttribute("href");
  return new URL(href, "http://localhost").searchParams;
}

describe("Connected Accounts balancing policy and aggregate View Logs", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStrategy = "cache_sticky_balanced";
    api.get.mockImplementation((url) => {
      if (String(url).includes("/account-pools/analytics")) {
        return Promise.resolve({ data: ANALYTICS_DATA });
      }
      if (String(url).endsWith("/models")) {
        return Promise.resolve({
          data: { object: "list", models: [], data: [] },
        });
      }
      return Promise.resolve({
        data: {
          accounts: ACCOUNTS,
          policy: { strategy: mockStrategy, fallback_to_byok: true },
          health: { total_accounts: 1, active_accounts: 1 },
        },
      });
    });
  });

  it("shows every one of the 6 gateway balancing strategies and keeps an unknown one visible", async () => {
    const strategies = [
      ["cache_sticky_balanced", "Cache-sticky round robin"],
      ["least_utilized", "Least loaded"],
      ["priority_fallback", "Priority failover"],
      ["round_robin", "Round robin"],
      ["prefix_sticky", "Prefix-sticky"],
      ["oauth_first_api_fallback", "OAuth first, API fallback"],
      ["custom_experimental_strategy", "custom_experimental_strategy"],
    ];
    for (const [value, label] of strategies) {
      mockStrategy = value;
      const { unmount } = renderWithProviders(<AccountPoolsPanel canEdit />);
      expect(await screen.findByText("Team Claude")).toBeInTheDocument();
      await waitFor(() =>
        expect(screen.getByTestId("pool-strategy-select")).toHaveValue(value),
      );
      expect(
        screen.getByRole("combobox", { name: /Balancing strategy/i }),
      ).toHaveTextContent(label);
      unmount();
    }
  });

  it("gives All Accounts user and key View Logs every account in the window", async () => {
    renderWithProviders(<AccountPoolsAnalyticsTab />);

    await screen.findByTestId("account-analytics-view-logs-user-user-1");
    for (const userId of ["user-1", "user-2"]) {
      const user = logsParams(`account-analytics-view-logs-user-${userId}`);
      expect(user.get("account_pool_id")).toBe("acct-b,acct-a");
      expect(user.get("user_id")).toBe(userId);
    }

    // Unattributed requests have no user to filter logs by.
    expect(
      screen.getByTestId("account-analytics-row-user-unattributed"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("account-analytics-view-logs-user-unattributed"),
    ).toBeNull();

    await userEvent.click(
      screen.getByTestId("account-analytics-subtab-api_key"),
    );
    const key1 = logsParams("account-analytics-view-logs-api_key-key-1");
    expect(key1.get("account_pool_id")).toBe("acct-b,acct-a");
    expect(key1.get("api_key_id")).toBe("key-1");
  });

  it("keeps View Logs of a row that names its own accounts to those", async () => {
    // The API names none today; the tab honours them if a row carries them.
    const answer = api.get.getMockImplementation();
    api.get.mockImplementation((url) =>
      String(url).includes("/account-pools/analytics")
        ? Promise.resolve({
            data: {
              ...ANALYTICS_DATA,
              by_user: ANALYTICS_DATA.by_user.map((row) =>
                row.user_id === "user-2"
                  ? { ...row, account_pool_ids: ["acct-b"] }
                  : row,
              ),
            },
          })
        : answer(url),
    );
    renderWithProviders(<AccountPoolsAnalyticsTab />);

    await screen.findByTestId("account-analytics-view-logs-user-user-2");
    expect(
      logsParams("account-analytics-view-logs-user-user-2").get(
        "account_pool_id",
      ),
    ).toBe("acct-b");
  });

  it("keeps a chosen account on user View Logs", async () => {
    renderWithProviders(
      <AccountPoolsAnalyticsTab selectedAccountId="acct-a" />,
    );

    await screen.findByTestId("account-analytics-view-logs-user-user-1");
    expect(
      logsParams("account-analytics-view-logs-user-user-1").get(
        "account_pool_id",
      ),
    ).toBe("acct-a");
  });

  it("opens Usage & Logs from the older ?tab=analytics link", async () => {
    renderWithProviders(
      <ConnectedAccountsPage />,
      "/dashboard/gateway/accounts?tab=analytics",
    );

    expect(
      await screen.findByTestId("account-pools-analytics-tab"),
    ).toBeInTheDocument();
  });
});
