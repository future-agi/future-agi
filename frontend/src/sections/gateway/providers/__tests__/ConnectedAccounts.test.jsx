import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import ConnectedAccountsPage from "../ConnectedAccountsPage";
import { faTestTheme } from "../../__tests__/faTheme";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(),
      post: vi.fn(),
      patch: vi.fn(),
      put: vi.fn(),
      delete: vi.fn(),
    },
  };
});

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

let mockCanEdit = true;
vi.mock("../../hooks/useGatewayAdmin", async (importOriginal) => ({
  ...(await importOriginal()),
  useGatewayAdmin: () => ({ canEdit: mockCanEdit, isLoading: false }),
}));

const renderPage = (initialEntry = "/dashboard/gateway/accounts") => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[initialEntry]}>
        <QueryClientProvider client={client}>
          <ThemeProvider theme={faTestTheme("light")}>
            <ConnectedAccountsPage />
          </ThemeProvider>
        </QueryClientProvider>
      </MemoryRouter>
    </HelmetProvider>,
  );
};

describe("ConnectedAccountsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockCanEdit = true;
    axios.get.mockImplementation((url) => {
      const normalized = String(url || "").replace(/\/+$/, "");
      if (normalized.endsWith("/agentcc/account-pools/analytics")) {
        // As futureagi/agentcc/views/account_pool_analytics.py answers.
        return Promise.resolve({
          data: {
            range: "7d",
            scope: "all",
            summary: {
              total_requests: 12,
              total_tokens: 4500,
              cached_tokens: 1200,
              total_cost_usd: 0.042,
              error_count: 0,
              error_rate_pct: 0,
              avg_latency_ms: 210,
              unique_users: 1,
              unique_api_keys: 1,
              active_accounts: 1,
            },
            by_account: [
              {
                account_pool_id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                scope: "workspace_pool",
                requests: 12,
                tokens: 4500,
                cached_tokens: 1200,
                cost_usd: 0.042,
                error_count: 0,
                error_rate_pct: 0,
                last_used_at: "2026-10-20T09:32:45Z",
                top_model: "gpt-5.3-codex",
              },
            ],
            by_user: [
              {
                user_id: "u1",
                email: "alice@example.com",
                name: "Alice",
                requests: 12,
                tokens: 4500,
                cached_tokens: 1200,
                cost_usd: 0.042,
                error_count: 0,
                error_rate_pct: 0,
                last_used_at: "2026-10-20T09:32:45Z",
                account_count: 1,
              },
            ],
            by_api_key: [
              {
                api_key_id: "gw_key_1",
                name: "Prod Key",
                key_prefix: "fai_live_cd",
                requests: 12,
                tokens: 4500,
                cached_tokens: 1200,
                cost_usd: 0.042,
                error_count: 0,
                error_rate_pct: 0,
                last_used_at: "2026-10-20T09:32:45Z",
                account_count: 1,
              },
            ],
            recent_logs: [],
          },
        });
      }
      if (normalized.endsWith("/agentcc/account-pools/models")) {
        return Promise.resolve({
          data: { object: "list", models: [], data: [] },
        });
      }
      if (normalized.endsWith("/agentcc/account-pools/policy")) {
        return Promise.resolve({
          data: { allow_shared_codex_subscriptions: false },
        });
      }
      if (normalized.endsWith("/agentcc/account-pools")) {
        return Promise.resolve({
          data: {
            accounts: [
              {
                id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                auth_type: "oauth",
                scope: "workspace_pool",
                paused: false,
                status: "active",
              },
            ],
            policy: {
              strategy: "cache_sticky_balanced",
              fallback_to_byok: true,
            },
            health: { total_accounts: 1, active_accounts: 1 },
          },
        });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it("renders OAuth connected accounts and supports usage and logs drilldown", async () => {
    renderPage();

    expect(await screen.findByText("Team Codex")).toBeTruthy();
    fireEvent.click(screen.getByTestId("pool-usage-btn-acc_codex_1"));
    expect(
      await screen.findByTestId("account-pools-analytics-tab"),
    ).toBeTruthy();
    expect(
      screen.getByTestId("account-analytics-open-logs-link"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1",
    );
  });

  it("renders per-user and per-API-key analytics tab with logs drilldown", async () => {
    renderPage();

    fireEvent.click(screen.getByTestId("connected-accounts-tab-usage"));

    await waitFor(() => {
      expect(screen.getByText("alice@example.com")).toBeTruthy();
    });
    // All Accounts: a user's and a key's logs span every account in the
    // window, not only their top account.
    expect(
      screen.getByTestId("account-analytics-view-logs-user-u1"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1&user_id=u1",
    );

    fireEvent.click(screen.getByTestId("account-analytics-subtab-api_key"));
    expect(screen.getByText("Prod Key")).toBeTruthy();
    expect(
      screen.getByTestId("account-analytics-view-logs-api_key-gw_key_1"),
    ).toHaveAttribute(
      "href",
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1&api_key_id=gw_key_1",
    );
  });

  describe("durability and honesty", () => {
    const accountsResponse = (accounts) => {
      const base = axios.get.getMockImplementation();
      axios.get.mockImplementation((url) => {
        const normalized = String(url || "").replace(/\/+$/, "");
        if (normalized.endsWith("/agentcc/account-pools")) {
          return Promise.resolve({
            data: {
              accounts,
              policy: {
                strategy: "cache_sticky_balanced",
                fallback_to_byok: true,
              },
              health: {
                total_accounts: accounts.length,
                active_accounts: accounts.length,
              },
            },
          });
        }
        return base(url);
      });
    };

    it("shows owner names and limits, never raw user ids", async () => {
      const uuid = "9f46c1d2-0000-4000-8000-123456789abc";
      accountsResponse([
        {
          id: "pool_9f46",
          label: "Team Codex",
          provider: "openai-codex",
          auth_type: "oauth",
          scope: "workspace_pool",
          owner_user_id: uuid,
          owner_name: "Ann Admin",
          daily_token_cap: 5000,
          monthly_usd_cap: 20,
          status: "active",
          quota: { rpm_limit: 100, rpm_remaining: 80, headroom_pct: 80 },
        },
      ]);
      const { container } = renderPage();
      expect(await screen.findByText("Ann Admin")).toBeTruthy();
      expect(container.textContent).not.toContain(uuid);
      expect(screen.getByText(/^0 \/ 5\.0K tokens\/day · Reset/)).toBeTruthy();
      expect(screen.getByText(/^\$0\.00 \/ \$20\/month · Reset/)).toBeTruthy();
      expect(screen.getByText("80/100 RPM")).toBeTruthy();
    });

    it("toggles scope and pauses via PATCH", async () => {
      accountsResponse([
        {
          id: "acc_1",
          label: "Mine",
          provider: "openai-codex",
          auth_type: "oauth",
          scope: "personal",
          paused: false,
          status: "active",
        },
      ]);
      axios.patch.mockResolvedValue({ data: {} });
      renderPage();
      fireEvent.click(await screen.findByTestId("pool-pause-toggle-acc_1"));
      await waitFor(() =>
        expect(axios.patch).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/acc_1"),
          { paused: true },
          expect.any(Object),
        ),
      );
      fireEvent.click(screen.getByTestId("pool-scope-toggle-acc_1"));
      await waitFor(() =>
        expect(axios.patch).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/acc_1"),
          { scope: "workspace_pool" },
          expect.any(Object),
        ),
      );
    });

    it("refreshes one account and tells how each part went", async () => {
      accountsResponse([
        {
          id: "acc_1",
          label: "Mine",
          provider: "openai-codex",
          auth_type: "oauth",
          scope: "personal",
          status: "active",
        },
      ]);
      axios.post.mockResolvedValue({
        data: {
          credentials: "ok",
          models: { status: "ok", count: 16 },
          usage: { status: "ok" },
        },
      });
      renderPage();
      fireEvent.click(
        await screen.findByTestId("pool-refresh-oauth-btn-acc_1"),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Refreshed: 16 models, limits up to date",
          { variant: "success" },
        ),
      );
      expect(axios.post).toHaveBeenCalledWith(
        "/agentcc/account-pools/acc_1/refresh/",
        {},
        expect.any(Object),
      );
    });

    it("offers Reconnect instead of Refresh for accounts that lost their sign-in", async () => {
      accountsResponse([
        {
          id: "acc_lost",
          label: "Lost",
          provider: "openai",
          auth_type: "oauth",
          scope: "personal",
          status: "active",
          needs_reconnect: true,
        },
      ]);
      renderPage();
      expect(await screen.findByText("Re-auth needed")).toBeTruthy();
      expect(
        screen.getByTestId("pool-refresh-oauth-btn-acc_lost"),
      ).toHaveTextContent("Reconnect");
      expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    });

    it("keeps Refresh for an account whose access token only ran out, and offers Reconnect once a refresh fails", async () => {
      const account = {
        id: "acc_idle",
        label: "Idle",
        provider: "google",
        auth_type: "oauth",
        scope: "personal",
        status: "expired",
        token_expires_at: new Date(Date.now() - 60_000).toISOString(),
      };
      accountsResponse([account]);
      renderPage();

      // The gateway still uses this account and renews its token itself.
      const button = await screen.findByTestId(
        "pool-refresh-oauth-btn-acc_idle",
      );
      expect(button).toHaveTextContent("Refresh");
      expect(
        screen.getByTestId("pool-health-badge-acc_idle"),
      ).toHaveTextContent("Token expired");
      expect(screen.queryByText("Re-auth needed")).toBeNull();

      axios.post.mockRejectedValue({
        response: {
          status: 502,
          data: {
            error: {
              code: "oauth_exchange_failed",
              message: "OAuth token exchange failed",
            },
          },
        },
      });
      fireEvent.click(button);
      await waitFor(() => expect(button).toHaveTextContent("Reconnect"));
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/agentcc/account-pools/acc_idle/refresh/"),
        {},
        expect.any(Object),
      );
    });

    it("shows Reconnect when a 200 refresh reports failed credentials", async () => {
      const account = {
        id: "acc_partial",
        label: "Partial",
        provider: "google",
        auth_type: "oauth",
        scope: "personal",
        status: "expired",
        token_expires_at: new Date(Date.now() - 60_000).toISOString(),
      };
      accountsResponse([account]);
      renderPage();

      const button = await screen.findByTestId(
        "pool-refresh-oauth-btn-acc_partial",
      );
      expect(button).toHaveTextContent("Refresh");

      axios.post.mockResolvedValue({
        data: {
          credentials: "failed",
          models: { status: "ok", count: 1 },
          usage: { status: "ok" },
        },
      });
      fireEvent.click(button);

      await waitFor(() => expect(button).toHaveTextContent("Reconnect"));
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/agentcc/account-pools/acc_partial/refresh/"),
        {},
        expect.any(Object),
      );
    });

    it("preserves scope and label when an admin reconnects a personal account", async () => {
      const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
      accountsResponse([
        {
          id: "acc_lost_personal",
          label: "My Personal Codex",
          provider: "openai-codex",
          auth_type: "oauth",
          scope: "personal",
          status: "active",
          needs_reconnect: true,
        },
      ]);
      axios.post.mockResolvedValue({
        data: {
          provider: "openai-codex",
          state: "reconnect-state",
          authorization_url:
            "https://auth.openai.com/oauth/authorize?state=reconnect-state",
          needs_manual_callback: true,
        },
      });
      renderPage();
      fireEvent.click(
        await screen.findByTestId("pool-refresh-oauth-btn-acc_lost_personal"),
      );
      expect(
        await screen.findByTestId("pool-scope-option-personal"),
      ).toHaveAttribute("aria-pressed", "true");
      expect(
        screen.getByTestId("pool-scope-option-workspace_pool"),
      ).toHaveAttribute("aria-pressed", "false");
      expect(screen.getByTestId("pool-account-label-input")).toHaveValue(
        "My Personal Codex",
      );
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/start"),
          expect.objectContaining({
            provider: "openai-codex",
            label: "My Personal Codex",
            scope: "personal",
          }),
          expect.any(Object),
        ),
      );
      openSpy.mockRestore();
    });

    it("opens the OAuth client form when the provider has no client app", async () => {
      accountsResponse([]);
      axios.post.mockRejectedValue({
        error: {
          code: "oauth_client_not_configured",
          message: "No OAuth client app is configured for this provider yet.",
        },
      });
      renderPage();
      fireEvent.click(await screen.findByTestId("featured-oauth-btn-openai"));
      fireEvent.click(await screen.findByTestId("pool-start-oauth-btn"));
      expect(
        await screen.findByTestId("pool-oauth-client-id-input"),
      ).toBeTruthy();
    });

    it("saves the BYOK & Credits fallback, also before the first account is connected", async () => {
      accountsResponse([]);
      axios.put.mockResolvedValue({
        data: { strategy: "cache_sticky_balanced", fallback_to_byok: false },
      });
      renderPage();
      const checkbox = await screen.findByTestId("byok-fallback-toggle");
      await waitFor(() => expect(checkbox).toBeEnabled());
      expect(screen.getByTestId("pool-strategy-select")).toBeEnabled();
      fireEvent.click(checkbox);
      await waitFor(() =>
        expect(axios.put).toHaveBeenCalledWith(
          "/agentcc/account-pools/policy",
          { fallback_to_byok: false },
          expect.any(Object),
        ),
      );
    });

    it("shows the reloaded policy after a fallback change is saved", async () => {
      const policy = {
        strategy: "cache_sticky_balanced",
        fallback_to_byok: true,
      };
      const base = axios.get.getMockImplementation();
      axios.get.mockImplementation((url) =>
        String(url).endsWith("/agentcc/account-pools")
          ? Promise.resolve({ data: { accounts: [], policy: { ...policy } } })
          : base(url),
      );
      axios.put.mockImplementation((_url, patch) => {
        Object.assign(policy, patch);
        return Promise.resolve({ data: { ...policy } });
      });
      renderPage();
      const checkbox = await screen.findByTestId("byok-fallback-toggle");
      // The controls stay disabled until the gateway's policy is loaded.
      await waitFor(() => expect(checkbox).not.toBeDisabled());
      expect(checkbox).toBeChecked();
      expect(screen.getByTestId("pool-strategy-select")).not.toBeDisabled();
      fireEvent.click(checkbox);
      await waitFor(() =>
        expect(axios.put).toHaveBeenCalledWith(
          "/agentcc/account-pools/policy",
          { fallback_to_byok: false },
          expect.any(Object),
        ),
      );
      await waitFor(() => expect(checkbox).not.toBeChecked());
    });

    it("saves caps from the limits dialog", async () => {
      accountsResponse([
        {
          id: "acc_1",
          label: "Mine",
          provider: "anthropic",
          auth_type: "oauth",
          scope: "personal",
          status: "active",
          daily_token_cap: 5000,
          monthly_usd_cap: 20,
        },
      ]);
      axios.patch.mockResolvedValue({ data: {} });
      renderPage();
      expect(
        await screen.findByText(/^0 \/ 5\.0K tokens\/day · Reset/),
      ).toBeTruthy();
      fireEvent.click(screen.getByTestId("pool-limits-btn-acc_1"));
      fireEvent.change(await screen.findByLabelText("Daily token limit"), {
        target: { value: "1000" },
      });
      fireEvent.change(screen.getByLabelText("Monthly USD limit"), {
        target: { value: "0" },
      });
      fireEvent.click(screen.getByText("Save limits"));
      await waitFor(() =>
        expect(axios.patch).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/acc_1"),
          { daily_token_cap: 1000, monthly_usd_cap: 0 },
          expect.any(Object),
        ),
      );
    });

    it("explains the HTTPS requirement up front on plain http installs", async () => {
      const origLocation = window.location;
      Object.defineProperty(window, "location", {
        configurable: true,
        value: new URL("http://192.168.1.50:3000/dashboard/gateway/accounts"),
      });
      try {
        accountsResponse([]);
        renderPage();
        fireEvent.click(await screen.findByTestId("featured-oauth-btn-google"));
        expect(
          await screen.findByText(/Browser sign-in needs HTTPS/),
        ).toBeTruthy();
        expect(screen.getByTestId("pool-start-oauth-btn").disabled).toBe(true);
      } finally {
        Object.defineProperty(window, "location", {
          configurable: true,
          value: origLocation,
        });
      }
    });

    it("toggles workspace sharing of Codex subscriptions", async () => {
      accountsResponse([]);
      axios.put.mockResolvedValue({ data: {} });
      renderPage();
      const toggle = await screen.findByTestId("codex-sharing-toggle");
      fireEvent.click(toggle);
      await waitFor(() =>
        expect(axios.put).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/policy"),
          { allow_shared_codex_subscriptions: true },
        ),
      );
    });

    it("displays explicit 'Models unverified' state and no repeated OAuth-only notice", async () => {
      window.localStorage.removeItem("agentcc_oauth_only_notice_dismissed");
      accountsResponse([
        {
          id: "acc_unverified_1",
          label: "Unverified Codex",
          provider: "openai-codex",
          auth_type: "oauth",
          scope: "personal",
          paused: false,
          models: ["custom-model-1"],
          user_models: ["custom-model-1"],
          discovered_models: [],
          models_verified: false,
          models_status: "unverified",
        },
      ]);
      renderPage();

      expect(await screen.findByText("Unverified Codex")).toBeTruthy();
      expect(screen.getByTestId("models-unverified-chip")).toBeTruthy();
      expect(screen.getByText("Models unverified")).toBeTruthy();

      // The page description already says OAuth only; no repeat notice.
      expect(screen.queryByTestId("oauth-only-owner-notice")).toBeNull();
    });

    it("lets members connect and manage personal accounts while gating workspace-pool and policy controls", async () => {
      mockCanEdit = false;
      axios.patch.mockResolvedValue({ data: {} });
      accountsResponse([
        {
          id: "acc_ws",
          label: "Team Claude",
          provider: "anthropic",
          auth_type: "oauth",
          scope: "workspace_pool",
          paused: false,
          status: "active",
        },
        {
          id: "acc_me",
          label: "My Personal Codex",
          provider: "openai-codex",
          auth_type: "oauth",
          scope: "personal",
          paused: false,
          status: "active",
        },
      ]);
      renderPage();
      expect(await screen.findByText("Team Claude")).toBeTruthy();

      // Policy controls are gated on canEdit
      expect(screen.getByTestId("byok-fallback-toggle").disabled).toBe(true);
      expect(screen.getByTestId("codex-sharing-toggle").disabled).toBe(true);
      expect(screen.getByTestId("pool-strategy-select")).toBeDisabled();

      // Workspace-pool account controls & scope toggles stay disabled for members
      const wsScopePill = screen.getByTestId("pool-scope-toggle-acc_ws");
      expect(wsScopePill).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(wsScopePill);
      expect(axios.patch).not.toHaveBeenCalled();
      const secondary = [
        "pool-pause-toggle",
        "pool-limits-btn",
        "pool-remove-btn",
      ];
      secondary.forEach((id) =>
        expect(screen.getByTestId(`${id}-acc_ws`)).toBeDisabled(),
      );
      expect(screen.getByTestId("pool-refresh-oauth-btn-acc_ws").disabled).toBe(
        true,
      );

      // Personal account management (Pause/Limits/Refresh/Disconnect) stays open to members
      expect(screen.getByTestId("pool-scope-toggle-acc_me")).toHaveAttribute(
        "aria-disabled",
        "true",
      );
      expect(screen.getByTestId("pool-refresh-oauth-btn-acc_me").disabled).toBe(
        false,
      );
      secondary.forEach((id) =>
        expect(screen.getByTestId(`${id}-acc_me`)).toBeEnabled(),
      );
      fireEvent.click(screen.getByTestId("pool-pause-toggle-acc_me"));
      await waitFor(() =>
        expect(axios.patch).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/acc_me"),
          { paused: true },
          expect.any(Object),
        ),
      );

      // Personal connect entry points stay enabled, defaulting AddPoolAccountDialog to personal scope
      const addClaudeBtn = screen.getByTestId("pool-group-add-anthropic");
      expect(addClaudeBtn.disabled).toBe(false);
      expect(screen.getByTestId("featured-oauth-btn-anthropic").disabled).toBe(
        false,
      );
      fireEvent.click(addClaudeBtn);
      expect(
        await screen.findByTestId("pool-scope-option-personal"),
      ).toHaveAttribute("aria-pressed", "true");
      const teamOption = screen.getByTestId("pool-scope-option-workspace_pool");
      expect(teamOption).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(teamOption);
      expect(screen.getByTestId("pool-scope-option-personal")).toHaveAttribute(
        "aria-pressed",
        "true",
      );
    });
  });
});
