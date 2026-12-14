import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import axios from "src/utils/axios";
import ConnectedAccountsPage from "../ConnectedAccountsPage";

const mockNavigate = vi.fn();
vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

describe("ConnectedAccountsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockImplementation((url) => {
      const normalized = String(url || "").replace(/\/+$/, "");
      if (normalized === "/agentcc/account-pools") {
        return Promise.resolve({
          data: {
            accounts: [
              {
                id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                scope: "workspace",
                paused: false,
              },
            ],
          },
        });
      }
      if (normalized === "/agentcc/account-pools/analytics") {
        return Promise.resolve({
          data: {
            summary: {
              total_requests: 12,
              total_tokens: 4500,
              total_cost_usd: 0.042,
              unique_users: 2,
              unique_api_keys: 1,
            },
            by_account: [
              {
                account_pool_id: "acc_codex_1",
                label: "Team Codex",
                provider: "openai-codex",
                requests: 12,
                tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            by_user: [
              {
                user_id: "u1",
                email: "alice@example.com",
                requests: 12,
                tokens: 4500,
                cost_usd: 0.042,
              },
            ],
            by_api_key: [
              {
                api_key_id: "gw_key_1",
                name: "Prod Key",
                requests: 12,
                tokens: 4500,
                cost_usd: 0.042,
              },
            ],
          },
        });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it("renders OAuth connected accounts and supports logs drilldown", async () => {
    render(
      <MemoryRouter>
        <ConnectedAccountsPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText("Team Codex")).toBeTruthy();
    expect(screen.getByText("openai-codex")).toBeTruthy();
    expect(screen.getByText("Connect OAuth Account")).toBeTruthy();

    fireEvent.click(screen.getByText("Logs"));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1",
    );
  });

  it("renders per-user and per-API-key analytics tab with logs drilldown", async () => {
    render(
      <MemoryRouter>
        <ConnectedAccountsPage />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("tab", { name: "Analytics" }));

    await waitFor(() => {
      expect(screen.getByText("alice@example.com")).toBeTruthy();
      expect(screen.getByText("Prod Key")).toBeTruthy();
    });

    fireEvent.click(screen.getByText("View logs"));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/gateway/logs?account_pool_id=acc_codex_1",
    );
  });

  describe("durability and honesty", () => {
    const origLocation = window.location;
    const setMockLocation = (href) => {
      const url = new URL(href);
      const assign = vi.fn();
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: {
          href: url.href,
          origin: url.origin,
          protocol: url.protocol,
          hostname: url.hostname,
          host: url.host,
          pathname: url.pathname,
          search: url.search,
          hash: url.hash,
          assign,
        },
      });
      return assign;
    };

    beforeEach(() => {
      window.sessionStorage.clear();
      setMockLocation("https://app.example.com/dashboard/gateway/accounts");
    });

    afterEach(() => {
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: origLocation,
      });
    });

    const accountsResponse = (accounts, oauthClientConfigs = []) => {
      const base = axios.get.getMockImplementation();
      axios.get.mockImplementation((url) => {
        const normalized = String(url || "").replace(/\/+$/, "");
        if (normalized === "/agentcc/account-pools") {
          return Promise.resolve({
            data: { accounts, oauth_client_configs: oauthClientConfigs },
          });
        }
        if (normalized === "/agentcc/account-pools/policy") {
          return Promise.resolve({
            data: { allow_shared_codex_subscriptions: false },
          });
        }
        return base(url);
      });
    };

    const renderPage = () =>
      render(
        <MemoryRouter>
          <ConnectedAccountsPage />
        </MemoryRouter>,
      );

    it("shows owner names and limits, never raw user ids", async () => {
      const uuid = "9f46c1d2-0000-4000-8000-123456789abc";
      accountsResponse([
        {
          id: "pool_9f46",
          label: "Team Codex",
          provider: "openai-codex",
          scope: "workspace",
          owner_user_id: uuid,
          owner_name: "Ann Admin",
          daily_token_cap: 5000,
          monthly_usd_cap: 20,
        },
      ]);
      renderPage();
      expect(await screen.findByText("Ann Admin")).toBeTruthy();
      expect(screen.queryByText(uuid)).toBeNull();
      expect(screen.getByText("5,000 tokens/day · $20/month")).toBeTruthy();
    });

    it("changes scope and pauses via PATCH", async () => {
      accountsResponse([
        { id: "acc_1", label: "Mine", provider: "anthropic", scope: "personal", paused: false },
      ]);
      axios.patch.mockResolvedValue({ data: {} });
      renderPage();
      fireEvent.click(await screen.findByText("Pause"));
      await waitFor(() =>
        expect(axios.patch).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/acc_1"),
          { paused: true },
        ),
      );
    });

    it("saves caps from the limits dialog", async () => {
      accountsResponse([
        { id: "acc_1", label: "Mine", provider: "anthropic", scope: "personal" },
      ]);
      axios.patch.mockResolvedValue({ data: {} });
      renderPage();
      fireEvent.click(await screen.findByText("Limits", { selector: "button" }));
      fireEvent.change(await screen.findByLabelText("Daily token limit"), {
        target: { value: "1000" },
      });
      fireEvent.click(screen.getByText("Save limits"));
      await waitFor(() =>
        expect(axios.patch).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/acc_1"),
          { daily_token_cap: 1000, monthly_usd_cap: 0 },
        ),
      );
    });

    it("offers Reconnect instead of Refresh for accounts that lost their sign-in", async () => {
      accountsResponse([
        {
          id: "acc_lost",
          label: "Lost",
          provider: "anthropic",
          scope: "personal",
          needs_reconnect: true,
        },
      ]);
      renderPage();
      expect(await screen.findByText("Reconnect needed")).toBeTruthy();
      expect(screen.getByText("Reconnect")).toBeTruthy();
      expect(screen.queryByText("Refresh")).toBeNull();
    });

    it("opens the OAuth client form and strips raw gateway strings when no client app is configured", async () => {
      accountsResponse([]);
      axios.post.mockRejectedValue({
        error: {
          code: "oauth_client_not_configured",
          message: "oauth client_id is not configured for this provider: google-oauth",
        },
      });
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.click(screen.getByText("Continue with OAuth"));
      expect(await screen.findByLabelText("Client ID")).toBeTruthy();
      expect(screen.getByText(/needs an OAuth client app/i)).toBeTruthy();
      expect(screen.queryByText(/oauth client_id is not configured/i)).toBeNull();
    });

    it("explains the HTTPS requirement up front on non-loopback plain http installs and blocks Reconnect too", async () => {
      setMockLocation("http://192.168.1.50:3000/dashboard/gateway/accounts");
      accountsResponse([
        {
          id: "acc_google_lost",
          label: "Team Gemini",
          provider: "google-oauth",
          scope: "personal",
          needs_reconnect: true,
        },
      ]);
      renderPage();
      const reconnectBtn = await screen.findByText("Reconnect", { selector: "button" });
      expect(reconnectBtn.closest("button").disabled).toBe(true);

      fireEvent.click(screen.getByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      fireEvent.click(await screen.findByText("Google Gemini (OAuth)"));
      expect(await screen.findByTestId("pool-oauth-https-required-alert")).toBeTruthy();
      expect(screen.getByText(/served over HTTPS/)).toBeTruthy();
      expect(
        screen.getByText("Continue with OAuth").closest("button").disabled,
      ).toBe(true);
    });

    it("offers OpenRouter PKCE, GitHub, xAI, and Kimi without Anthropic and lets OpenRouter reach consent on loopback http and https", async () => {
      const assign = setMockLocation("http://127.0.0.1:3000/dashboard/gateway/accounts");
      accountsResponse([]);
      axios.post.mockResolvedValue({
        data: {
          provider: "openrouter-oauth",
          state: "or-state-1",
          authorization_url: "https://openrouter.ai/auth?callback_url=http%3A%2F%2F127.0.0.1%3A3000%2Fdashboard%2Fgateway%2Faccounts%3Fstate%3Dor-state-1&code_challenge=abc&code_challenge_method=S256",
        },
      });
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      expect(await screen.findByText("OpenRouter (OAuth PKCE)")).toBeTruthy();
      expect(screen.getByText("GitHub Models / Copilot (OAuth)")).toBeTruthy();
      expect(screen.getByText("xAI Grok (OAuth)")).toBeTruthy();
      expect(screen.getByText("Kimi / Moonshot (OAuth)")).toBeTruthy();
      expect(screen.queryByText(/Anthropic|Claude/i)).toBeNull();

      fireEvent.click(screen.getByText("OpenRouter (OAuth PKCE)"));
      const continueBtn = screen.getByText("Continue with OAuth").closest("button");
      expect(continueBtn.disabled).toBe(false);
      fireEvent.click(continueBtn);

      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/start"),
          expect.objectContaining({
            provider: "openrouter-oauth",
            redirect_uri: "http://127.0.0.1:3000/dashboard/gateway/accounts",
          }),
        ),
      );
      expect(assign).toHaveBeenCalledWith(expect.stringContaining("https://openrouter.ai/auth"));
    });

    it("unconfigured Google opens the Custom OAuth Client form directly with Continue disabled, and configured Google reaches consent", async () => {
      const assign = setMockLocation("https://app.example.com/dashboard/gateway/accounts");
      accountsResponse([], []);
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      fireEvent.click(await screen.findByText("Google Gemini (OAuth)"));

      expect(await screen.findByTestId("pool-oauth-client-required-alert")).toBeTruthy();
      expect(screen.getByTestId("pool-oauth-client-form")).toBeTruthy();
      expect(screen.getByLabelText("Client ID")).toBeTruthy();
      expect(
        screen.getByText("Continue with OAuth").closest("button").disabled,
      ).toBe(true);
      expect(screen.queryByText(/invalid input:/i)).toBeNull();

      axios.put = vi.fn().mockResolvedValue({
        data: { provider: "google-oauth", client_id: "123.apps.googleusercontent.com" },
      });
      axios.post.mockResolvedValue({
        data: {
          provider: "google-oauth",
          state: "g-state-1",
          authorization_url: "https://accounts.google.com/o/oauth2/v2/auth?client_id=123.apps.googleusercontent.com",
        },
      });
      fireEvent.change(screen.getByLabelText("Client ID"), {
        target: { value: "123.apps.googleusercontent.com" },
      });
      fireEvent.click(screen.getByText("Save client"));

      await waitFor(() =>
        expect(axios.put).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/client-config"),
          expect.objectContaining({
            provider: "google-oauth",
            client_id: "123.apps.googleusercontent.com",
          }),
        ),
      );
      await waitFor(() =>
        expect(assign).toHaveBeenCalledWith(
          expect.stringContaining("https://accounts.google.com/o/oauth2/v2/auth"),
        ),
      );
    });

    it("enables Continue immediately for Google when a saved OAuth client config already exists", async () => {
      const assign = setMockLocation("https://app.example.com/dashboard/gateway/accounts");
      accountsResponse([], [
        { provider: "google-oauth", client_id: "saved.apps.googleusercontent.com", configured: true },
      ]);
      axios.post.mockResolvedValue({
        data: {
          provider: "google-oauth",
          state: "g-state-2",
          authorization_url: "https://accounts.google.com/o/oauth2/v2/auth?client_id=saved.apps.googleusercontent.com",
        },
      });
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      fireEvent.click(await screen.findByText("Google Gemini (OAuth)"));

      expect(screen.queryByTestId("pool-oauth-client-required-alert")).toBeNull();
      const continueBtn = screen.getByText("Continue with OAuth").closest("button");
      expect(continueBtn.disabled).toBe(false);
      fireEvent.click(continueBtn);

      await waitFor(() =>
        expect(assign).toHaveBeenCalledWith(
          expect.stringContaining("https://accounts.google.com/o/oauth2/v2/auth"),
        ),
      );
    });

    it("completes browser OAuth callback on /dashboard/gateway/accounts by calling oauth/exchange", async () => {
      window.sessionStorage.setItem(
        "agentcc_pending_oauth_flow",
        JSON.stringify({
          provider: "openrouter-oauth",
          label: "My OpenRouter",
          scope: "personal",
          state: "st-callback-1",
          redirect_uri: "https://app.example.com/dashboard/gateway/accounts",
        }),
      );
      setMockLocation(
        "https://app.example.com/dashboard/gateway/accounts?code=auth-code-99&state=st-callback-1",
      );
      accountsResponse([]);
      axios.post.mockResolvedValue({
        data: {
          account: { id: "acc_or_1", provider: "openrouter", label: "My OpenRouter" },
        },
      });
      renderPage();

      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/exchange"),
          expect.objectContaining({
            code: "auth-code-99",
            state: "st-callback-1",
            provider: "openrouter-oauth",
          }),
        ),
      );
      expect(await screen.findByTestId("oauth-callback-success")).toBeTruthy();
    });

    it("supports manual callback URL paste for OpenAI Codex and never leaks raw invalid input text", async () => {
      setMockLocation("http://192.168.1.50:3000/dashboard/gateway/accounts");
      accountsResponse([]);
      axios.post
        .mockResolvedValueOnce({
          data: {
            provider: "openai-codex",
            state: "codex-st-1",
            needs_manual_callback: true,
            redirect_uri: "http://localhost:1455/auth/callback",
            authorization_url: "https://auth.openai.com/oauth/authorize?client_id=app_test",
          },
        })
        .mockResolvedValueOnce({
          data: {
            account: { id: "acc_codex_new", provider: "openai-codex", label: "Codex" },
          },
        });

      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.click(screen.getByText("Continue with OAuth"));

      expect(await screen.findByTestId("oauth-manual-callback-form")).toBeTruthy();
      expect(screen.getByTestId("oauth-manual-auth-link").getAttribute("href")).toContain(
        "https://auth.openai.com/oauth/authorize",
      );
      fireEvent.change(screen.getByLabelText("Callback URL or authorization code"), {
        target: { value: "http://localhost:1455/auth/callback?code=cdx_42&state=codex-st-1" },
      });
      fireEvent.click(screen.getByText("Complete sign-in"));

      await waitFor(() =>
        expect(axios.post).toHaveBeenLastCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/exchange"),
          expect.objectContaining({
            code: "cdx_42",
            state: "codex-st-1",
            provider: "openai-codex",
          }),
        ),
      );
      expect(await screen.findByTestId("oauth-callback-success")).toBeTruthy();
    });

    it("maps raw invalid input errors to readable copy", async () => {
      accountsResponse([]);
      axios.post.mockRejectedValue({
        error: {
          code: "invalid_request",
          message: "invalid input: redirect_uri must use https and a public host",
        },
      });
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.click(screen.getByText("Continue with OAuth"));
      expect(await screen.findByText(/requires a public HTTPS HOST_API/i)).toBeTruthy();
      expect(screen.queryByText(/invalid input:/i)).toBeNull();
    });

    it("toggles workspace sharing of Codex subscriptions", async () => {
      accountsResponse([]);
      axios.put = vi.fn().mockResolvedValue({ data: {} });
      renderPage();
      fireEvent.click(await screen.findByRole("checkbox"));
      await waitFor(() =>
        expect(axios.put).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/policy"),
          { allow_shared_codex_subscriptions: true },
        ),
      );
    });

    it("displays explicit 'Models unverified' state and dismissible OAuth-only owner notice", async () => {
      window.localStorage.removeItem("agentcc_oauth_only_notice_dismissed");
      accountsResponse([
        {
          id: "acc_unverified_1",
          label: "Unverified Codex",
          provider: "openai-codex",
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
  });
});
