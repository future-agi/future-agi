import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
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
    const accountsResponse = (accounts, extra = {}) => {
      const base = axios.get.getMockImplementation();
      axios.get.mockImplementation((url) => {
        const normalized = String(url || "").replace(/\/+$/, "");
        if (normalized === "/agentcc/account-pools") {
          return Promise.resolve({ data: { accounts, ...extra } });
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
        fireEvent.click(await screen.findByText("Connect OAuth Account"));
        fireEvent.click(screen.getByText("Continue with OAuth"));
        expect(await screen.findByLabelText("Client ID")).toBeTruthy();
        expect(
          screen.getByText("No OAuth client app is configured for this provider yet."),
        ).toBeTruthy();
      } finally {
        locSpy.mockRestore();
        expect(window.location.protocol).toBe(originalProtocol);
      }
    });

    it("explains the HTTPS requirement up front on plain http installs", async () => {
      accountsResponse([]);
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      fireEvent.click(await screen.findByRole("option", { name: "Google Gemini (OAuth)" }));
      expect(await screen.findByText(/served over HTTPS/)).toBeTruthy();
      expect(
        screen.getByText("Continue with OAuth").closest("button").disabled,
      ).toBe(true);
    });

    it("hides Codex sign-in and sharing toggle when not configured or disabled", async () => {
      accountsResponse([]);
      renderPage();
      await screen.findByText("No OAuth accounts connected yet.");
      expect(
        screen.queryByText(/Allow sharing one personal Codex/i),
      ).toBeNull();
      expect(screen.queryByRole("checkbox")).toBeNull();

      fireEvent.click(screen.getByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      expect(screen.queryByRole("option", { name: "OpenAI Codex (OAuth)" })).toBeNull();
      expect(screen.getByRole("option", { name: "Google Gemini (OAuth)" })).toBeTruthy();
    });

    it("hides Codex sign-in when switch is on but OAuth client is unconfigured", async () => {
      accountsResponse([], {
        codex_subscription_enabled: false,
        codex_oauth_configured: false,
        oauth_providers: [{ id: "gemini" }],
      });
      renderPage();
      await screen.findByText("No OAuth accounts connected yet.");
      fireEvent.click(screen.getByText("Connect OAuth Account"));
      fireEvent.mouseDown(screen.getByLabelText("OAuth Provider"));
      expect(screen.queryByRole("option", { name: "OpenAI Codex (OAuth)" })).toBeNull();
    });

    it("shows Codex sign-in locked to personal scope only when enabled and configured", async () => {
      accountsResponse([], {
        codex_subscription_enabled: true,
        codex_oauth_configured: true,
        oauth_providers: [{ id: "openai-codex" }, { id: "gemini" }],
      });
      axios.post.mockResolvedValue({ data: {} });
      renderPage();
      fireEvent.click(await screen.findByText("Connect OAuth Account"));
      expect(await screen.findByText("OpenAI Codex (OAuth)")).toBeTruthy();

      const scopeSelect = screen.getByLabelText("Scope");
      expect(scopeSelect.getAttribute("aria-disabled")).toBe("true");
      expect(scopeSelect.textContent).toBe("Personal");
      fireEvent.mouseDown(scopeSelect);
      expect(screen.queryByRole("option", { name: "Workspace" })).toBeNull();

      fireEvent.click(screen.getByText("Continue with OAuth"));
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          expect.stringContaining("/agentcc/account-pools/oauth/start"),
          expect.objectContaining({
            provider: "openai-codex",
            scope: "personal",
          }),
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

    it("hides Refresh for Codex rows (including provider=openai with empty oauth_provider) when sign-in is disabled and shows it when enabled", async () => {
      const mixedRows = [
        {
          id: "acc_codex_explicit",
          label: "Codex Explicit",
          provider: "openai-codex",
          oauth_provider: "openai-codex",
          scope: "personal",
          paused: false,
        },
        {
          id: "acc_openai_implicit",
          label: "OpenAI Implicit Codex",
          provider: "openai",
          oauth_provider: "",
          scope: "workspace",
          paused: false,
        },
        {
          id: "acc_gemini_shared",
          label: "Gemini Shared",
          provider: "gemini",
          oauth_provider: "google-oauth",
          scope: "workspace",
          paused: false,
        },
      ];

      // 1. Switch disabled: Codex rows (explicit + provider=openai empty oauth_provider) hide Refresh,
      //    lock scope to Personal, while Gemini still shows Refresh.
      accountsResponse(mixedRows, {
        codex_subscription_enabled: false,
        codex_oauth_configured: false,
        oauth_providers: [{ id: "gemini" }],
      });
      const { unmount } = renderPage();
      expect(await screen.findByText("Codex Explicit")).toBeTruthy();
      expect(screen.getByText("OpenAI Implicit Codex")).toBeTruthy();
      expect(screen.getByText("Gemini Shared")).toBeTruthy();

      const implicitRow = screen.getByText("OpenAI Implicit Codex").closest("tr");
      const explicitRow = screen.getByText("Codex Explicit").closest("tr");
      const geminiRow = screen.getByText("Gemini Shared").closest("tr");

      expect(explicitRow.textContent).not.toContain("Refresh");
      expect(implicitRow.textContent).not.toContain("Refresh");
      expect(geminiRow.textContent).toContain("Refresh");

      const implicitScope = screen.getByLabelText("Scope for OpenAI Implicit Codex");
      expect(implicitScope.getAttribute("aria-disabled")).toBe("true");
      expect(implicitScope.textContent).toBe("Personal");
      unmount();

      // 2. Switch enabled & configured: Refresh reappears on Codex rows too.
      accountsResponse(mixedRows, {
        codex_subscription_enabled: true,
        codex_oauth_configured: true,
        oauth_providers: [{ id: "openai-codex" }, { id: "gemini" }],
      });
      renderPage();
      expect(await screen.findByText("Codex Explicit")).toBeTruthy();
      expect(screen.getByText("Codex Explicit").closest("tr").textContent).toContain("Refresh");
      expect(screen.getByText("OpenAI Implicit Codex").closest("tr").textContent).toContain("Refresh");
      expect(screen.getByText("Gemini Shared").closest("tr").textContent).toContain("Refresh");
    });
  });
});
