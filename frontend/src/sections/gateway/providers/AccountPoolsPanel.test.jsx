import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";

import AccountPoolsPanel from "./AccountPoolsPanel";
import ConnectedAccountsPage from "./ConnectedAccountsPage";
import {
  FEATURED_OAUTH_PROVIDERS,
  MORE_OAUTH_PROVIDERS,
  OAUTH_SUBSCRIPTION_PROVIDERS,
  OFFICIAL_16_PROVIDERS,
} from "./providerBrands";
import { faTestTheme } from "../__tests__/faTheme";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({ default: api }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, isLoading: false }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const ACCOUNTS = [
  {
    id: "a1",
    provider: "anthropic",
    label: "Claude Max #1",
    email: "alice@team.io",
    auth_type: "oauth2",
    scope: "workspace_pool",
    status: "active",
    owner_user_id: "u1",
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
  {
    id: "a2",
    provider: "anthropic",
    label: "Claude Max #2",
    email: "bob@team.io",
    auth_type: "oauth2",
    scope: "workspace_pool",
    status: "reauth_required",
    owner_user_id: "u2",
    strategy: "cache_sticky_balanced",
    quota: {
      headroom_pct: 100,
      utilization_pct: 0,
      cache_hit_rate_pct: 52,
    },
  },
  {
    id: "a3",
    provider: "google",
    label: "My Gemini",
    auth_type: "oauth2",
    scope: "personal",
    status: "cooling",
    owner_user_id: "u1",
    strategy: "cache_sticky_balanced",
    quota: {
      headroom_pct: 0,
      utilization_pct: 100,
      cooldown_until: new Date(Date.now() + 90000).toISOString(),
    },
  },
];

// The gateway's list (ListModels in agentcc-gateway internal/accountpool).
const POOL_MODELS = [
  {
    id: "claude-sonnet-4-5",
    provider: "anthropic",
    account_count: 2,
    active_accounts: 1,
    cooling_accounts: 0,
    headroom_pct: 80,
    scopes: ["workspace_pool"],
    auth_types: ["oauth2"],
  },
];

function mockApis() {
  api.get.mockImplementation((url) =>
    Promise.resolve({
      data: url.endsWith("/models")
        ? { object: "list", models: POOL_MODELS, data: POOL_MODELS }
        : {
            accounts: ACCOUNTS,
            policy: {
              strategy: "cache_sticky_balanced",
              fallback_to_byok: true,
            },
            health: {
              total_accounts: 3,
              active_accounts: 1,
              cooling_accounts: 1,
              headroom_pct: 60,
              default_strategy: "cache_sticky_balanced",
              cache_hit_rate_pct: 74,
            },
          },
    }),
  );
  api.patch.mockResolvedValue({ data: {} });
  api.put.mockResolvedValue({
    data: {
      strategy: "least_utilized",
      fallback_to_byok: false,
    },
  });
  api.delete.mockResolvedValue({ data: {} });
  api.post.mockResolvedValue({
    data: {
      strategy: "least_utilized",
      fallback_to_byok: false,
      model_count: 24,
    },
  });
}

function setupPanel() {
  mockApis();
  return render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ThemeProvider theme={faTestTheme("light")}>
        <AccountPoolsPanel canEdit />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function setupPage() {
  mockApis();
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={["/dashboard/gateway/accounts"]}>
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <ThemeProvider theme={faTestTheme("light")}>
            <ConnectedAccountsPage />
          </ThemeProvider>
        </QueryClientProvider>
      </MemoryRouter>
    </HelmetProvider>,
  );
}

describe("AccountPoolsPanel & ConnectedAccountsPage (Vorflux OAuth-Only)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("renders OAuth-only catalog (zero API-key-only providers), grouped multi-account Zone 1, and 2-tier Zone 2", async () => {
    setupPanel();
    expect(await screen.findByText("Claude Max #1")).toBeInTheDocument();
    expect(screen.getByText("Claude Max #2")).toBeInTheDocument();
    expect(screen.getByText("My Gemini")).toBeInTheDocument();

    // Grouped by provider with inline "+ Add another"
    const claudeGroup = screen.getByTestId("pool-provider-group-anthropic");
    expect(within(claudeGroup).getByText("2 accounts")).toBeInTheDocument();
    expect(
      within(claudeGroup).getByTestId("pool-group-add-anthropic"),
    ).toHaveTextContent("Add account");

    // Scope pills & live health badges
    expect(screen.getByTestId("pool-scope-toggle-a1")).toHaveTextContent(
      "Team pool",
    );
    expect(screen.getByTestId("pool-scope-toggle-a3")).toHaveTextContent(
      "Only me",
    );
    expect(screen.getByTestId("pool-health-badge-a1")).toHaveTextContent(
      "Active",
    );
    expect(screen.getByTestId("pool-health-badge-a2")).toHaveTextContent(
      "Re-auth needed",
    );
    expect(screen.getByTestId("pool-health-badge-a3")).toHaveTextContent(
      "Rate-limited",
    );
    expect(screen.getByText(/74% cache hit/)).toBeInTheDocument();

    // Featured 4-col OAuth cards
    expect(FEATURED_OAUTH_PROVIDERS).toHaveLength(4);
    expect(
      screen.getByTestId("featured-oauth-btn-anthropic"),
    ).toHaveTextContent("Sign in with Claude");
    expect(screen.getByTestId("featured-oauth-btn-openai")).toHaveTextContent(
      "Sign in with OpenAI Codex",
    );
    expect(screen.getByTestId("featured-oauth-btn-google")).toHaveTextContent(
      "Sign in with Google",
    );
    expect(screen.getByTestId("featured-oauth-btn-github")).toHaveTextContent(
      "Sign in with GitHub",
    );

    // More OAuth / OIDC Subscriptions
    expect(MORE_OAUTH_PROVIDERS.map((p) => p.id)).toEqual([
      "openrouter",
      "xai",
      "kimi",
      "qwen",
      "devin",
      "meta",
      "azure",
      "custom",
    ]);
    for (const p of MORE_OAUTH_PROVIDERS) {
      expect(screen.getByTestId(`more-oauth-btn-${p.id}`)).toHaveTextContent(
        "Connect via OAuth",
      );
    }

    // Zero API-key-only providers on /accounts (while OFFICIAL_16_PROVIDERS remains intact)
    expect(OFFICIAL_16_PROVIDERS).toHaveLength(16);
    const oauthIds = OAUTH_SUBSCRIPTION_PROVIDERS.map((p) => p.id);
    expect(oauthIds).not.toContain("deepseek");
    expect(oauthIds).not.toContain("mistral");
    expect(oauthIds).not.toContain("groq");
    expect(oauthIds).not.toContain("bedrock");
    expect(screen.queryByText(/DeepSeek/i)).toBeNull();
    expect(screen.queryByText(/Mistral/i)).toBeNull();
    expect(screen.queryByText(/Groq/i)).toBeNull();
    expect(screen.queryByText(/AWS Bedrock/i)).toBeNull();
    expect(screen.queryByText(/Add API Key/i)).toBeNull();
  });

  it("saves the balancing strategy and the BYOK fallback for an admin", async () => {
    setupPanel();
    await screen.findByText("Claude Max #1");

    const fallbackToggle = screen.getByTestId("byok-fallback-toggle");
    expect(fallbackToggle).toBeChecked();
    expect(fallbackToggle).not.toBeDisabled();
    expect(screen.getByTestId("pool-strategy-select")).not.toBeDisabled();

    await userEvent.click(
      screen.getByRole("combobox", { name: /Balancing strategy/i }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "Least loaded" }),
    );
    expect(api.put).toHaveBeenLastCalledWith(
      "/agentcc/account-pools/policy",
      { strategy: "least_utilized" },
      expect.anything(),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Balancing set to Least loaded",
        { variant: "success" },
      ),
    );

    // The policy controls share one busy state while a change is saved.
    await waitFor(() => expect(fallbackToggle).not.toBeDisabled());
    await userEvent.click(fallbackToggle);
    expect(api.put).toHaveBeenLastCalledWith(
      "/agentcc/account-pools/policy",
      { fallback_to_byok: false },
      expect.anything(),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "BYOK & Credits fallback disabled",
        { variant: "success" },
      ),
    );
    expect(api.put).toHaveBeenCalledTimes(2);
  });

  it("keeps the saved policy and shows an error when a change is refused", async () => {
    setupPanel();
    await screen.findByText("Claude Max #1");
    api.put.mockRejectedValue({
      error: { code: "forbidden", message: "Admin access is required" },
    });

    const fallbackToggle = screen.getByTestId("byok-fallback-toggle");
    await userEvent.click(fallbackToggle);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(expect.any(String), {
        variant: "error",
      }),
    );
    await waitFor(() => expect(fallbackToggle).not.toBeDisabled());
    expect(fallbackToggle).toBeChecked();
  });

  it("saves the balancing strategy and the BYOK fallback of an admin, and shows what the gateway took", async () => {
    // The gateway's PoolPolicy (agentcc-gateway accountpool/types.go), as the
    // account list and the policy PUT answer it.
    let gatewayPolicy = {
      strategy: "cache_sticky_balanced",
      managed_prompt_caching: true,
      soft_balance_cap_pct: 80,
      sticky_affinity_ttl_sec: 600,
      fallback_to_byok: true,
    };
    setupPanel();
    const answer = api.get.getMockImplementation();
    api.get.mockImplementation(async (url) => {
      if (url.endsWith("/policy/"))
        return {
          data: { ...gatewayPolicy, allow_shared_codex_subscriptions: false },
        };
      const { data } = await answer(url);
      return {
        data: data.accounts ? { ...data, policy: gatewayPolicy } : data,
      };
    });
    api.put.mockImplementation(async (_url, patch) => {
      gatewayPolicy = { ...gatewayPolicy, ...patch };
      return { data: gatewayPolicy };
    });
    await screen.findByText("Claude Max #1");

    const strategySelect = screen.getByRole("combobox", {
      name: /Balancing strategy/i,
    });
    await userEvent.click(strategySelect);
    await userEvent.click(
      await screen.findByRole("option", { name: "Least loaded" }),
    );
    expect(api.put).toHaveBeenLastCalledWith(
      "/agentcc/account-pools/policy",
      { strategy: "least_utilized" },
      expect.anything(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("pool-strategy-select")).toHaveValue(
        "least_utilized",
      ),
    );

    const fallbackToggle = screen.getByTestId("byok-fallback-toggle");
    expect(fallbackToggle).toBeChecked();
    await waitFor(() => expect(fallbackToggle).toBeEnabled());
    await userEvent.click(fallbackToggle);
    expect(api.put).toHaveBeenLastCalledWith(
      "/agentcc/account-pools/policy",
      { fallback_to_byok: false },
      expect.anything(),
    );
    await waitFor(() => expect(fallbackToggle).not.toBeChecked());
    expect(screen.getByTestId("pool-strategy-select")).toHaveValue(
      "least_utilized",
    );
  });

  it("keeps showing the balancing saved here when the gateway goes away afterwards", async () => {
    // Django while the gateway is away: the list is its saved copy, without a
    // policy (AccountPoolsCollectionView), and a policy PUT answers 502
    // (_forward_gateway), which the axios interceptor rejects flattened.
    let away = false;
    let gatewayPolicy = {
      strategy: "cache_sticky_balanced",
      managed_prompt_caching: true,
      soft_balance_cap_pct: 80,
      sticky_affinity_ttl_sec: 600,
      fallback_to_byok: true,
    };
    mockApis();
    const answer = api.get.getMockImplementation();
    api.get.mockImplementation(async (url) => {
      if (url.endsWith("/policy/"))
        return {
          data: { ...gatewayPolicy, allow_shared_codex_subscriptions: false },
        };
      const { data } = await answer(url);
      if (!data.accounts) return { data };
      return {
        data: away
          ? {
              accounts: ACCOUNTS,
              oauth_client_configs: [],
              source: "persisted",
            }
          : { ...data, policy: gatewayPolicy },
      };
    });
    api.put.mockImplementation(async (_url, patch) => {
      gatewayPolicy = { ...gatewayPolicy, ...patch };
      return { data: gatewayPolicy };
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={faTestTheme("light")}>
          <AccountPoolsPanel canEdit />
        </ThemeProvider>
      </QueryClientProvider>,
    );
    await screen.findByText("Claude Max #1");

    await userEvent.click(
      screen.getByRole("combobox", { name: /Balancing strategy/i }),
    );
    await userEvent.click(
      await screen.findByRole("option", { name: "Least loaded" }),
    );
    const fallbackToggle = screen.getByTestId("byok-fallback-toggle");
    await waitFor(() => expect(fallbackToggle).toBeEnabled());

    // The next change is refused, so only the first one is saved.
    away = true;
    api.put.mockRejectedValue({
      error: {
        code: "gateway_unavailable",
        message: "Gateway request failed: connection refused",
      },
      statusCode: 502,
    });
    await userEvent.click(fallbackToggle);
    await client.invalidateQueries({ queryKey: ["gateway", "account-pools"] });

    expect(
      await screen.findByTestId("pool-saved-copy-notice"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("pool-strategy-select")).toHaveValue(
      "least_utilized",
    );
    expect(screen.getByTestId("pool-strategy-select")).toBeDisabled();
    expect(fallbackToggle).toBeChecked();
    expect(fallbackToggle).toBeDisabled();
  });

  it("keeps Codex sharing enabled, offers Refresh Models, and toggles scope", async () => {
    setupPanel();
    await screen.findByText("Claude Max #1");

    // An admin manages the workspace accounts, so Refresh Models is offered.
    expect(
      screen.getByTestId("connected-accounts-refresh-models-btn"),
    ).toBeInTheDocument();

    // Codex workspace sharing persists via PUT
    const codexSharingToggle = screen.getByTestId("codex-sharing-toggle");
    expect(codexSharingToggle).not.toBeDisabled();
    await userEvent.click(codexSharingToggle);
    expect(api.put).toHaveBeenCalledWith("/agentcc/account-pools/policy/", {
      allow_shared_codex_subscriptions: true,
    });

    // Toggle scope via PATCH
    await userEvent.click(screen.getByTestId("pool-scope-toggle-a3"));
    expect(api.patch).toHaveBeenCalledWith(
      "/agentcc/account-pools/a3",
      { scope: "workspace_pool" },
      expect.anything(),
    );
  });

  it("supports the prefix-sticky strategy and fallback policy for an admin", async () => {
    setupPanel();
    await screen.findByText("Claude Max #1");

    const fallbackToggle = screen.getByTestId("byok-fallback-toggle");
    expect(fallbackToggle).toBeChecked();
    expect(fallbackToggle).toBeEnabled();
    await userEvent.click(fallbackToggle);
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith(
        "/agentcc/account-pools/policy",
        { fallback_to_byok: false },
        expect.anything(),
      ),
    );

    const strategySelect = screen.getByRole("combobox", {
      name: /Balancing strategy/i,
    });
    await waitFor(() =>
      expect(strategySelect).not.toHaveAttribute("aria-disabled", "true"),
    );
    await userEvent.click(strategySelect);
    await userEvent.click(
      await screen.findByRole("option", { name: "Prefix-sticky" }),
    );
    await waitFor(() =>
      expect(api.put).toHaveBeenCalledWith(
        "/agentcc/account-pools/policy",
        { strategy: "prefix_sticky" },
        expect.anything(),
      ),
    );
  });

  it("preserves scope and label when an admin reconnects a personal account", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    api.get.mockImplementation((url) =>
      Promise.resolve({
        data: url.endsWith("/models")
          ? { object: "list", models: [], data: [] }
          : {
              accounts: [
                {
                  id: "acc_personal_reauth",
                  provider: "openai-codex",
                  label: "My Personal Codex",
                  auth_type: "oauth",
                  scope: "personal",
                  status: "reauth_required",
                  needs_reconnect: true,
                },
              ],
              policy: {
                strategy: "cache_sticky_balanced",
                fallback_to_byok: true,
              },
              health: { total_accounts: 1 },
            },
      }),
    );
    api.post.mockResolvedValue({
      data: {
        provider: "openai-codex",
        state: "reauth-state-1",
        authorization_url:
          "https://auth.openai.com/oauth/authorize?state=reauth-state-1",
        needs_manual_callback: true,
      },
    });

    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider theme={faTestTheme("light")}>
          <AccountPoolsPanel canEdit />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    await userEvent.click(
      await screen.findByTestId("pool-refresh-oauth-btn-acc_personal_reauth"),
    );

    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByTestId("pool-scope-option-personal")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      dialog.getByTestId("pool-scope-option-workspace_pool"),
    ).toHaveAttribute("aria-pressed", "false");
    expect(dialog.getByTestId("pool-account-label-input")).toHaveValue(
      "My Personal Codex",
    );

    await userEvent.click(dialog.getByTestId("pool-start-oauth-btn"));
    expect(api.post).toHaveBeenCalledWith(
      "/agentcc/account-pools/oauth/start",
      expect.objectContaining({
        provider: "openai-codex",
        label: "My Personal Codex",
        scope: "personal",
      }),
      expect.anything(),
    );
    openSpy.mockRestore();
  });

  it("opens OAuth-only modal from + Add another with zero API key tab and supports Disconnect confirm", async () => {
    setupPanel();
    await screen.findByText("Claude Max #1");

    // Click "+ Add another" on Claude group
    await userEvent.click(screen.getByTestId("pool-group-add-anthropic"));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText("Connect Claude (Pro / Max)")).toBeInTheDocument();
    expect(dialog.getByText("Team shared pool")).toBeInTheDocument();
    expect(dialog.getByText("Personal (Only me)")).toBeInTheDocument();
    expect(dialog.getByTestId("pool-start-oauth-btn")).toHaveTextContent(
      "Continue to Claude sign-in",
    );
    expect(dialog.queryByTestId("pool-tab-api-key")).toBeNull();
    expect(dialog.queryByTestId("pool-api-key-input")).toBeNull();
    await userEvent.click(dialog.getByText("Cancel"));

    // Disconnect via DS ConfirmDialog
    await userEvent.click(screen.getByTestId("pool-remove-btn-a1"));
    const confirmBtn = await screen.findByTestId("confirm-remove-account-btn");
    // It says what happens here, and that the provider is not asked.
    expect(
      screen.getByText(
        /Its stored sign-in is removed here\. To end it at the provider too, remove this app's access in your account settings there\./,
      ),
    ).toBeInTheDocument();
    await userEvent.click(confirmBtn);
    expect(api.delete).toHaveBeenCalledWith(
      "/agentcc/account-pools/a1",
      expect.anything(),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Subscription disconnected. Its stored sign-in was removed here.",
        { variant: "success" },
      ),
    );
  });

  it("renders OAuth Accounts & Usage & Logs tabs and calm Providers (BYOK) cross-link on ConnectedAccountsPage", async () => {
    setupPage();
    expect(await screen.findByText("Claude Max #1")).toBeInTheDocument();
    expect(
      screen.getByTestId("connected-accounts-tab-accounts"),
    ).toHaveTextContent("OAuth accounts");
    expect(
      screen.getByTestId("connected-accounts-tab-usage"),
    ).toHaveTextContent("Usage and logs");
    const byokLink = screen.getByTestId("accounts-to-providers-link");
    expect(byokLink).toHaveTextContent("Providers");
    expect(byokLink).toHaveAttribute("href", "/dashboard/gateway/providers");
  });

  it("renders Paused/Capped status badges accurately, supports Pause/Resume toggle, hides raw UUIDs, and filters legacy api_key rows", async () => {
    api.get.mockImplementation((url) =>
      Promise.resolve({
        data: url.endsWith("/models")
          ? { object: "list", models: [], data: [] }
          : {
              accounts: [
                {
                  id: "p1",
                  provider: "anthropic",
                  label: "Paused Claude",
                  auth_type: "oauth2",
                  scope: "workspace_pool",
                  status: "paused",
                  paused: true,
                  owner_user_id: "019d7001-3330-7501-a1f1-raw-uuid-secret",
                  quota: { headroom_pct: 100, utilization_pct: 0 },
                },
                {
                  id: "c1",
                  provider: "google",
                  label: "Capped Gemini",
                  auth_type: "oauth2",
                  scope: "personal",
                  status: "capped",
                  paused: false,
                  owner_user_id: "u-cap-raw-id",
                  daily_token_cap: 10000,
                  quota: { headroom_pct: 0, utilization_pct: 100 },
                },
                {
                  id: "legacy-key",
                  provider: "openai",
                  label: "Legacy API Key Should Hide",
                  auth_type: "api_key",
                  scope: "workspace_pool",
                  status: "active",
                  quota: { headroom_pct: 100, utilization_pct: 0 },
                },
              ],
              policy: {
                strategy: "cache_sticky_balanced",
                fallback_to_byok: true,
              },
              health: { total_accounts: 2 },
            },
      }),
    );
    api.patch.mockResolvedValue({ data: {} });

    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider theme={faTestTheme("light")}>
          <AccountPoolsPanel canEdit />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Paused Claude")).toBeInTheDocument();
    expect(screen.getByTestId("pool-health-badge-p1")).toHaveTextContent(
      "Paused",
    );
    expect(screen.getByTestId("pool-health-badge-c1")).toHaveTextContent(
      "Capped",
    );
    expect(screen.queryByText("Legacy API Key Should Hide")).toBeNull();
    expect(
      screen.queryByText("019d7001-3330-7501-a1f1-raw-uuid-secret"),
    ).toBeNull();
    expect(screen.getByText("No limit set")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("pool-pause-toggle-p1"));
    expect(api.patch).toHaveBeenCalledWith(
      "/agentcc/account-pools/p1",
      { paused: false },
      expect.anything(),
    );
  });

  // What GET /agentcc/account-pools answers while the gateway does not
  // (account_pool_persistence.list_persisted_accounts): no status, quota,
  // policy or health.
  it("says that a saved copy is not the live state of the accounts", async () => {
    const saved = {
      id: "s1",
      provider: "anthropic",
      label: "Saved Claude",
      auth_type: "oauth2",
      scope: "workspace_pool",
      owner_user_id: "u1",
      models: [],
      user_models: [],
      discovered_models: [],
      models_verified: true,
      models_status: "verified",
      paused: false,
      oauth_provider: "anthropic",
      priority: 0,
      weight: 1,
      daily_token_cap: 5000,
      monthly_usd_cap: 0,
      needs_reconnect: false,
      created_at: "2026-12-01T10:00:00+00:00",
    };
    // The policy read answers the saved choice then (AccountPoolsPolicyView).
    const savedPolicy = {
      strategy: "round_robin",
      fallback_to_byok: false,
      allow_shared_codex_subscriptions: false,
      source: "persisted",
    };
    api.get.mockImplementation((url) =>
      Promise.resolve({
        data: url.endsWith("/models")
          ? { object: "list", models: [], data: [] }
          : url.endsWith("/policy/")
            ? savedPolicy
            : {
                accounts: [
                  saved,
                  { ...saved, id: "s2", needs_reconnect: true },
                ],
                oauth_client_configs: [],
                source: "persisted",
              },
      }),
    );
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider theme={faTestTheme("light")}>
          <AccountPoolsPanel canEdit />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByTestId("pool-health-badge-s1")).toHaveTextContent(
      "Status unknown",
    );
    expect(screen.getByTestId("pool-health-badge-s2")).toHaveTextContent(
      "Re-auth needed",
    );
    expect(screen.getByTestId("pool-saved-copy-notice")).toBeInTheDocument();
    expect(screen.queryByText(/cache hit/)).toBeNull();
    expect(screen.getAllByText("Usage unknown")).toHaveLength(2);
    expect(screen.getAllByText("5,000 tokens/day")).toHaveLength(2);
    // The saved balancing shows, not the default, and nothing can be changed
    // until the gateway answers.
    const fallbackToggle = screen.getByTestId("byok-fallback-toggle");
    await waitFor(() =>
      expect(screen.getByTestId("pool-strategy-select")).toHaveValue(
        "round_robin",
      ),
    );
    expect(screen.getByTestId("pool-strategy-select")).toBeDisabled();
    expect(fallbackToggle).not.toBeChecked();
    expect(fallbackToggle).toBeDisabled();
    await userEvent.hover(screen.getByText(/Fall back to Providers/i));
    expect(
      await screen.findByText(/The gateway did not answer/),
    ).toBeInTheDocument();
  });

  it("shows no saved-copy notice for the gateway's own answer", async () => {
    setupPanel();
    expect(await screen.findByText("Claude Max #1")).toBeInTheDocument();
    expect(screen.queryByTestId("pool-saved-copy-notice")).toBeNull();
  });

  it("permits personal connect & self-management when canEdit is false while locking workspace-pool controls", async () => {
    mockApis();
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ThemeProvider theme={faTestTheme("light")}>
          <AccountPoolsPanel canEdit={false} />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Claude Max #1")).toBeInTheDocument();
    expect(screen.getByTestId("byok-fallback-toggle")).toBeDisabled();
    expect(screen.getByTestId("pool-strategy-select")).toBeDisabled();
    expect(screen.getByTestId("pool-pause-toggle-a1")).toBeDisabled();
    expect(screen.getByTestId("pool-limits-btn-a1")).toBeDisabled();
    expect(screen.getByTestId("pool-remove-btn-a1")).toBeDisabled();

    // Personal account a3 can be managed cleanly by its owner
    expect(screen.getByTestId("pool-pause-toggle-a3")).not.toBeDisabled();
    expect(screen.getByTestId("pool-limits-btn-a3")).not.toBeDisabled();
    expect(screen.getByTestId("pool-remove-btn-a3")).not.toBeDisabled();
    expect(screen.getByTestId("featured-oauth-btn-google")).not.toBeDisabled();

    await userEvent.click(screen.getByTestId("pool-pause-toggle-a3"));
    expect(api.patch).toHaveBeenCalledWith(
      "/agentcc/account-pools/a3",
      { paused: true },
      expect.anything(),
    );
  });
});
