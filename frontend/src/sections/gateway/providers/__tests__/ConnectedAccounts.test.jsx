import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "@mui/material/styles";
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
        return Promise.resolve({
          data: {
            source: "live",
            range: "7d",
            scope: "all",
            summary: {
              total_requests: 12,
              total_tokens: 4500,
              cached_tokens: 1200,
              cache_hit_rate: 26.7,
              total_cost_usd: 0.042,
              error_count: 0,
              error_rate: 0,
              avg_latency_ms: 210,
              unique_users: 2,
              unique_api_keys: 1,
              active_accounts: 1,
            },
            by_account: [
              {
                account_pool_id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                requests: 12,
                total_tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            by_user: [
              {
                user_id: "u1",
                user_email: "alice@example.com",
                requests: 12,
                total_tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            by_api_key: [
              {
                api_key_id: "gw_key_1",
                api_key_name: "Prod Key",
                requests: 12,
                total_tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            recent_logs: [],
          },
        });
      }
      if (normalized.endsWith("/agentcc/account-pools/models")) {
        return Promise.resolve({ data: { models: [] } });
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
    const accountsResponse = (accounts, extra = {}) => {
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
              ...extra,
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
      expect(screen.getByText("5,000 tokens/day · $20/month")).toBeTruthy();
      expect(screen.getByText("80/100 RPM")).toBeTruthy();
    });

    it("toggles scope and pauses via PATCH", async () => {
      accountsResponse([
        {
          id: "acc_1",
          label: "Mine",
          provider: "anthropic",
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

    it("offers Reconnect instead of Refresh for accounts that lost their sign-in", async () => {
      accountsResponse(
        [
          {
            id: "acc_lost",
            label: "Lost",
            provider: "openai",
            auth_type: "oauth",
            scope: "personal",
            status: "active",
            needs_reconnect: true,
          },
        ],
        {
          codex_subscription_enabled: true,
          codex_oauth_configured: true,
          oauth_providers: [{ id: "openai-codex" }],
        },
      );
      renderPage();
      expect(await screen.findByText("Re-auth needed")).toBeTruthy();
      expect(
        screen.getByTestId("pool-refresh-oauth-btn-acc_lost"),
      ).toHaveTextContent("Reconnect");
      expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();
    });

    it("preserves scope and label when an admin reconnects a personal account", async () => {
      const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
      accountsResponse(
        [
          {
            id: "acc_lost_personal",
            label: "My Personal Codex",
            provider: "openai-codex",
            auth_type: "oauth",
            scope: "personal",
            status: "active",
            needs_reconnect: true,
          },
        ],
        {
          codex_subscription_enabled: true,
          codex_oauth_configured: true,
          oauth_providers: [{ id: "openai-codex" }],
        },
      );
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
      const originalProtocol = window.location.protocol;
      const locSpy = vi.spyOn(window, "location", "get").mockReturnValue({
        ...window.location,
        protocol: "https:",
      });
      try {
        accountsResponse([]);
        axios.post.mockRejectedValue({
          error: {
            code: "oauth_client_not_configured",
            message: "No OAuth client app is configured for this provider yet.",
          },
        });
        renderPage();
        fireEvent.click(await screen.findByTestId("featured-oauth-btn-google"));
        fireEvent.click(await screen.findByTestId("pool-start-oauth-btn"));
        expect(
          await screen.findByTestId("pool-oauth-client-id-input"),
        ).toBeTruthy();
      } finally {
        locSpy.mockRestore();
        expect(window.location.protocol).toBe(originalProtocol);
      }
    });

    it("disables balancing select and BYOK & Credits fallback while PUT policy is unavailable on dev", async () => {
      accountsResponse([]);
      axios.put.mockResolvedValue({ data: {} });
      renderPage();
      const checkbox = await screen.findByTestId("byok-fallback-toggle");
      expect(checkbox).toBeDisabled();
      expect(screen.getByTestId("pool-strategy-select")).toBeDisabled();
      fireEvent.click(checkbox);
      expect(axios.put).not.toHaveBeenCalled();
    });

    it("saves caps from the limits dialog", async () => {
      accountsResponse([
        {
          id: "acc_1",
          label: "Mine",
          provider: "anthropic",
          auth_type: "oauth",
          scope: "personal",
          daily_token_cap: 5000,
          monthly_usd_cap: 20,
        },
      ]);
      axios.patch.mockResolvedValue({ data: {} });
      renderPage();
      expect(
        await screen.findByText("5,000 tokens/day · $20/month"),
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
        expect(await screen.findByText(/served over HTTPS/)).toBeTruthy();
        expect(screen.getByTestId("pool-start-oauth-btn").disabled).toBe(true);
      } finally {
        Object.defineProperty(window, "location", {
          configurable: true,
          value: origLocation,
        });
      }
    });

    it("hides Codex sign-in and sharing toggle when not configured or disabled", async () => {
      accountsResponse([]);
      renderPage();
      await screen.findByTestId("pool-empty-state");
      expect(
        screen.queryByText(/Allow sharing one personal Codex/i),
      ).toBeNull();
      expect(screen.queryByTestId("codex-sharing-toggle")).toBeNull();
      expect(screen.queryByTestId("featured-oauth-btn-openai")).toBeNull();
      expect(screen.getByTestId("featured-oauth-btn-google")).toBeTruthy();

      fireEvent.click(screen.getByTestId("featured-oauth-btn-google"));
      expect(await screen.findByTestId("add-pool-account-dialog")).toBeTruthy();
      expect(
        screen.queryByRole("option", { name: /OpenAI Codex/i }),
      ).toBeNull();
    });

    it("hides Codex sign-in when switch is on but OAuth client is unconfigured", async () => {
      accountsResponse([], {
        codex_subscription_enabled: true,
        codex_oauth_configured: false,
        oauth_providers: [{ id: "gemini" }],
      });
      renderPage();
      await screen.findByTestId("pool-empty-state");
      expect(screen.queryByTestId("featured-oauth-btn-openai")).toBeNull();
    });

    it("shows Codex sign-in locked to personal scope only when enabled and configured", async () => {
      const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
      accountsResponse([], {
        codex_subscription_enabled: true,
        codex_oauth_configured: true,
        oauth_providers: [{ id: "openai-codex" }, { id: "gemini" }],
      });
      axios.post.mockResolvedValue({
        data: {
          provider: "openai-codex",
          state: "codex-state",
          authorization_url:
            "https://auth.openai.com/oauth/authorize?state=codex-state",
          needs_manual_callback: true,
        },
      });
      renderPage();
      fireEvent.click(await screen.findByTestId("featured-oauth-btn-openai"));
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

      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/start"),
          expect.objectContaining({
            provider: "openai-codex",
            scope: "personal",
          }),
          expect.any(Object),
        ),
      );
      openSpy.mockRestore();
    });

    it("hides Refresh for Codex rows (including provider=openai with empty oauth_provider) when sign-in is disabled and shows it when enabled", async () => {
      const mixedRows = [
        {
          id: "acc_codex_explicit",
          label: "Codex Explicit",
          provider: "openai-codex",
          oauth_provider: "openai-codex",
          auth_type: "oauth",
          scope: "personal",
          paused: false,
          status: "active",
        },
        {
          id: "acc_openai_implicit",
          label: "OpenAI Implicit Codex",
          provider: "openai",
          oauth_provider: "",
          auth_type: "oauth",
          scope: "workspace",
          paused: false,
          status: "active",
        },
        {
          id: "acc_gemini_shared",
          label: "Gemini Shared",
          provider: "gemini",
          oauth_provider: "google-oauth",
          auth_type: "oauth",
          scope: "workspace",
          paused: false,
          status: "active",
        },
      ];

      accountsResponse(mixedRows, {
        codex_subscription_enabled: false,
        codex_oauth_configured: false,
        oauth_providers: [{ id: "gemini" }],
      });
      const { unmount } = renderPage();
      expect(await screen.findByText("Codex Explicit")).toBeTruthy();
      expect(screen.getByText("OpenAI Implicit Codex")).toBeTruthy();
      expect(screen.getByText("Gemini Shared")).toBeTruthy();

      expect(
        screen.queryByTestId("pool-refresh-oauth-btn-acc_codex_explicit"),
      ).toBeNull();
      expect(
        screen.queryByTestId("pool-refresh-oauth-btn-acc_openai_implicit"),
      ).toBeNull();
      expect(
        screen.getByTestId("pool-refresh-oauth-btn-acc_gemini_shared"),
      ).toBeTruthy();

      const implicitScope = screen.getByTestId(
        "pool-scope-toggle-acc_openai_implicit",
      );
      expect(implicitScope).toHaveAttribute("aria-disabled", "true");
      expect(implicitScope).toHaveTextContent("Only Me");
      unmount();

      accountsResponse(mixedRows, {
        codex_subscription_enabled: true,
        codex_oauth_configured: true,
        oauth_providers: [{ id: "openai-codex" }, { id: "gemini" }],
      });
      renderPage();
      expect(await screen.findByText("Codex Explicit")).toBeTruthy();
      expect(
        screen.getByTestId("pool-refresh-oauth-btn-acc_codex_explicit"),
      ).toBeTruthy();
      expect(
        screen.getByTestId("pool-refresh-oauth-btn-acc_openai_implicit"),
      ).toBeTruthy();
      expect(
        screen.getByTestId("pool-refresh-oauth-btn-acc_gemini_shared"),
      ).toBeTruthy();
    });

    it("displays explicit 'Models unverified' state and dismissible OAuth-only owner notice", async () => {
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

      const notice = screen.getByTestId("oauth-only-owner-notice");
      expect(notice).toBeTruthy();
      expect(notice.textContent).toMatch(/OAuth-only/i);
      const closeBtn = notice.querySelector("button");
      fireEvent.click(closeBtn);
      expect(screen.queryByTestId("oauth-only-owner-notice")).toBeNull();
    });

    it("lets members connect and manage personal accounts while gating workspace-pool and policy controls", async () => {
      mockCanEdit = false;
      axios.patch.mockResolvedValue({ data: {} });
      accountsResponse(
        [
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
        ],
        {
          codex_subscription_enabled: true,
          codex_oauth_configured: true,
          oauth_providers: [{ id: "openai-codex" }],
        },
      );
      renderPage();
      expect(await screen.findByText("Team Claude")).toBeTruthy();

      // Policy controls are gated on canEdit
      expect(screen.getByTestId("byok-fallback-toggle").disabled).toBe(true);
      expect(screen.queryByTestId("codex-sharing-toggle")).toBeNull();
      expect(screen.getByTestId("pool-strategy-select")).toBeDisabled();

      // Workspace-pool account controls & scope toggles stay disabled for members
      const wsScopePill = screen.getByTestId("pool-scope-toggle-acc_ws");
      expect(wsScopePill).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(wsScopePill);
      expect(axios.patch).not.toHaveBeenCalled();
      expect(screen.getByTestId("pool-pause-toggle-acc_ws").disabled).toBe(
        true,
      );
      expect(screen.getByTestId("pool-limits-btn-acc_ws").disabled).toBe(true);
      expect(screen.getByTestId("pool-remove-btn-acc_ws").disabled).toBe(true);
      expect(screen.getByTestId("pool-refresh-oauth-btn-acc_ws").disabled).toBe(
        true,
      );

      // Personal account management (Pause/Limits/Refresh/Disconnect) stays open to members
      expect(screen.getByTestId("pool-scope-toggle-acc_me")).toHaveAttribute(
        "aria-disabled",
        "true",
      );
      expect(screen.getByTestId("pool-pause-toggle-acc_me").disabled).toBe(
        false,
      );
      expect(screen.getByTestId("pool-limits-btn-acc_me").disabled).toBe(false);
      expect(screen.getByTestId("pool-remove-btn-acc_me").disabled).toBe(false);
      expect(screen.getByTestId("pool-refresh-oauth-btn-acc_me").disabled).toBe(
        false,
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
