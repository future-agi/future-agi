import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AccountPoolsPanel from "./AccountPoolsPanel";
import { OFFICIAL_16_PROVIDERS } from "./providerBrands";
import { faTestTheme } from "../__tests__/faTheme";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: api }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const ACCOUNTS = [
  {
    id: "a1", provider: "openai", label: "Prod OpenAI", auth_type: "api_key",
    scope: "workspace_pool", status: "active", owner_user_id: "u1",
    key_fingerprint: "sk-...9f2a", strategy: "cache_sticky_balanced",
    quota: {
      headroom_pct: 80, utilization_pct: 20, rpm_limit: 100, rpm_remaining: 80,
      cache_hit_rate_pct: 74, cache_read_tokens: 18500, sticky_sessions: 3,
    },
  },
  {
    id: "a2", provider: "google", label: "My Gemini", auth_type: "oauth2",
    scope: "personal", status: "cooling", owner_user_id: "u1",
    key_fingerprint: "oauth-...", strategy: "cache_sticky_balanced",
    quota: {
      headroom_pct: 0, utilization_pct: 100,
      cooldown_until: new Date(Date.now() + 90000).toISOString(),
    },
  },
];

function setup() {
  api.get.mockImplementation((url) =>
    Promise.resolve({
      data: url.endsWith("/models")
        ? { models: [{ id: "gpt-5", provider: "openai", account_count: 1, active_accounts: 1, headroom_pct: 80 }] }
        : {
            accounts: ACCOUNTS,
            policy: { strategy: "cache_sticky_balanced", managed_prompt_caching: true, soft_balance_cap_pct: 80 },
            health: {
              total_accounts: 2, active_accounts: 1, cooling_accounts: 1,
              headroom_pct: 40, default_strategy: "cache_sticky_balanced",
              managed_prompt_caching: true, soft_balance_cap_pct: 80,
              cache_hit_rate_pct: 74, total_cache_read_tokens: 18500,
              estimated_cache_savings_usd: 0.037, total_sticky_sessions: 3,
            },
          },
    }),
  );
  api.patch.mockResolvedValue({ data: {} });
  api.post.mockResolvedValue({
    data: { strategy: "least_utilized", managed_prompt_caching: false, model_count: 48, provider_count: 16 },
  });
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <ThemeProvider theme={faTestTheme("light")}>
        <AccountPoolsPanel canEdit />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("AccountPoolsPanel (Connected Accounts)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("renders 4 KPIs, 16-provider quick-connect grid, cache hit telemetry, and cooldown", async () => {
    setup();
    expect(await screen.findByText("Prod OpenAI")).toBeInTheDocument();
    expect(screen.getByTestId("pool-health-total")).toHaveTextContent("2");
    expect(screen.getByTestId("pool-health-cache-hit")).toHaveTextContent("74%");
    expect(screen.getByTestId("pool-failover-status")).toHaveTextContent("Active");
    expect(screen.getByTestId("pool-scope-toggle-a1")).toHaveTextContent("Team Shared");
    expect(screen.getByTestId("pool-scope-toggle-a2")).toHaveTextContent("Personal · Only me");
    expect(screen.getByText(/429 cooldown/)).toBeInTheDocument();

    // All 16 official providers rendered in Quick Connect grid
    expect(OFFICIAL_16_PROVIDERS).toHaveLength(16);
    for (const p of OFFICIAL_16_PROVIDERS) {
      expect(screen.getByTestId(`quick-connect-provider-${p.id}`)).toBeInTheDocument();
    }
  });

  it("updates balancing policy, toggles managed prompt caching, and refreshes models", async () => {
    setup();
    await screen.findByText("Prod OpenAI");

    await userEvent.click(screen.getByTestId("strategy-option-least_utilized"));
    expect(api.post).toHaveBeenCalledWith(
      "/agentcc/account-pools/policy",
      { strategy: "least_utilized" },
      expect.anything(),
    );

    await userEvent.click(screen.getByTestId("managed-prompt-caching-toggle"));
    expect(api.post).toHaveBeenCalledWith(
      "/agentcc/account-pools/policy",
      { managed_prompt_caching: false },
      expect.anything(),
    );

    await userEvent.click(screen.getByTestId("refresh-pool-models-btn"));
    expect(api.post).toHaveBeenCalledWith(
      "/agentcc/account-pools/models/refresh",
      {},
      expect.anything(),
    );
  });

  it("filters to Cooling and toggles scope via PATCH", async () => {
    setup();
    await screen.findByText("Prod OpenAI");
    await userEvent.click(screen.getByTestId("pool-filter-cooling"));
    expect(screen.queryByText("Prod OpenAI")).toBeNull();
    await userEvent.click(screen.getByTestId("pool-scope-toggle-a2"));
    expect(api.patch).toHaveBeenCalledWith(
      "/agentcc/account-pools/a2",
      { scope: "workspace_pool" },
      expect.anything(),
    );
  });

  it("opens Connect <Provider> dialog from quick-connect grid and client-connect modal", async () => {
    setup();
    await screen.findByText("Prod OpenAI");

    await userEvent.click(screen.getByTestId("quick-connect-provider-xai"));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText("Connect xAI (Grok)")).toBeInTheDocument();
    expect(dialog.getByText("Who can use this account?")).toBeInTheDocument();
    expect(dialog.getByText("Team Shared")).toBeInTheDocument();
    expect(dialog.getByText("Personal (Only me)")).toBeInTheDocument();
    await userEvent.click(dialog.getByText("Cancel"));

    await userEvent.click(screen.getByTestId("use-in-clients-btn"));
    const clientDialog = within(await screen.findByTestId("client-connect-dialog"));
    expect(clientDialog.getByText(/ANTHROPIC_BASE_URL/)).toBeInTheDocument();
  });
});
