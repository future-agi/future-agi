import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import AddPoolAccountDialog from "../AddPoolAccountDialog";
import {
  OAUTH_SUBSCRIPTION_PROVIDERS,
  OFFICIAL_16_PROVIDERS,
  isSupportedOmegaCliLoginCommand,
} from "../providerBrands";
import {
  extractPoolError,
  isBrowserOAuthCallbackSupported,
} from "../hooks/useAccountPools";

const { mockPost } = vi.hoisted(() => ({
  mockPost: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    post: mockPost,
    get: vi.fn(),
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

function renderDialog(props = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ThemeProvider theme={createTheme()}>
        <AddPoolAccountDialog open onClose={vi.fn()} {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("AddPoolAccountDialog (Vorflux OAuth-Only 2-Step Modal)", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockPost.mockResolvedValue({ data: { id: "pool_1" } });
  });

  it("renders minimal 2-step OAuth sign-in with ZERO API key tab or Anthropic OAuth option", () => {
    renderDialog({ initialProvider: "openai" });
    expect(
      screen.getByText("Connect OpenAI Codex (ChatGPT Plus / Pro)"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("pool-scope-option-workspace_pool")).toHaveTextContent(
      "Team Shared Pool",
    );
    expect(screen.getByTestId("pool-scope-option-personal")).toHaveTextContent(
      "Personal (Only me)",
    );
    expect(screen.getByTestId("pool-start-oauth-btn")).toHaveTextContent(
      "Sign in with OpenAI Codex ↗",
    );
    // Strictly zero API key tabs/inputs and zero Anthropic/Claude OAuth options
    expect(screen.queryByTestId("pool-tab-api-key")).toBeNull();
    expect(screen.queryByTestId("pool-api-key-input")).toBeNull();
    expect(screen.queryByText(/Add API Key/i)).toBeNull();
    expect(screen.queryByText(/Claude \(Pro \/ Max\)/i)).toBeNull();
    expect(screen.queryByText(/Sign in with Claude/i)).toBeNull();
  });

  it("falls back to first OAuth provider if an API-key-only provider id (including anthropic) is passed", () => {
    renderDialog({ initialProvider: "anthropic" });
    expect(
      screen.getByText("Connect OpenAI Codex (ChatGPT Plus / Pro)"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("pool-api-key-input")).toBeNull();
  });

  it("hides Connect via Terminal / CLI when a provider has no supported CLI subscription handoff (OME-1519)", () => {
    for (const providerId of ["openai", "google", "github", "devin", "meta", "custom"]) {
      const view = renderDialog({ initialProvider: providerId });
      expect(screen.queryByTestId("toggle-cli-connect-btn")).toBeNull();
      expect(screen.queryByTestId("pool-cli-command")).toBeNull();
      view.unmount();
    }
  });

  it("ensures every defined cliCommand across providerBrands maps to a supported Omega CLI vendor and flag set (OME-1519)", () => {
    const allProviders = [
      ...OFFICIAL_16_PROVIDERS,
      ...OAUTH_SUBSCRIPTION_PROVIDERS,
    ];
    for (const provider of allProviders) {
      if (provider.cliCommand != null) {
        expect(
          isSupportedOmegaCliLoginCommand(provider.cliCommand),
          `${provider.id}: ${provider.cliCommand}`,
        ).toBe(true);
        expect(provider.cliCommand).not.toContain("--gateway");
      }
    }
    expect(isSupportedOmegaCliLoginCommand("omega login google --gateway https://gw.example")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login github")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login devin")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login meta")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login google --oauth")).toBe(true);
  });

  it("saves Custom OAuth Client via /agentcc/account-pools/oauth/client-config and resets on provider switch", async () => {
    renderDialog({ initialProvider: "openai" });
    fireEvent.click(screen.getByTestId("toggle-oauth-client-config-btn"));
    fireEvent.change(screen.getByTestId("pool-oauth-client-id-input"), {
      target: { value: "cid-codex-team-42" },
    });
    fireEvent.change(screen.getByTestId("pool-oauth-client-secret-input"), {
      target: { value: "sec-temp-1" },
    });
    fireEvent.click(screen.getByTestId("save-oauth-client-config-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/client-config",
        expect.objectContaining({
          provider: "openai-codex",
          client_id: "cid-codex-team-42",
        }),
        expect.any(Object),
      );
    });

    // Switch provider -> Client ID & Secret reset cleanly
    fireEvent.change(screen.getByTestId("pool-provider-select"), {
      target: { value: "google" },
    });
    expect(screen.getByTestId("pool-oauth-client-id-input")).toHaveValue("");
    expect(screen.getByTestId("pool-oauth-client-secret-input")).toHaveValue("");
  });

  it("supports OpenAI Codex PKCE sign-in with Vorflux localhost:1455 callback paste exchange", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    const onClose = vi.fn();
    mockPost
      .mockResolvedValueOnce({
        data: {
          provider: "openai-codex",
          state: "codex-state-123",
          redirect_uri: "http://localhost:1455/auth/callback",
          needs_manual_callback: true,
          authorization_url:
            "https://auth.openai.com/oauth/authorize?client_id=test-oauth-client-id&state=codex-state-123",
          code_challenge_method: "S256",
        },
      })
      .mockResolvedValueOnce({
        data: {
          provider: "openai-codex",
          state: "codex-state-123",
          account: { id: "pool_codex_1", provider: "openai" },
        },
      });

    renderDialog({ initialProvider: "codex", onClose });
    expect(
      screen.getByText("Connect OpenAI Codex (ChatGPT Plus / Pro)"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("pool-start-oauth-btn")).toHaveTextContent(
      "Sign in with OpenAI Codex ↗",
    );

    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "openai-codex",
          redirect_uri: undefined,
        }),
        expect.any(Object),
      );
    });
    expect(openSpy).toHaveBeenCalledWith(
      expect.stringContaining("https://auth.openai.com/oauth/authorize"),
      "_blank",
      "noopener,noreferrer",
    );

    const pasteInput = await screen.findByTestId(
      "pool-oauth-callback-url-input",
    );
    fireEvent.change(pasteInput, {
      target: {
        value:
          "http://localhost:1455/auth/callback?code=codex_code_99&state=codex-state-123",
      },
    });
    fireEvent.click(screen.getByTestId("pool-complete-codex-signin-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/exchange",
        {
          callback_url:
            "http://localhost:1455/auth/callback?code=codex_code_99&state=codex-state-123",
          state: "codex-state-123",
        },
        expect.any(Object),
      );
    });
    expect(onClose).toHaveBeenCalled();
    openSpy.mockRestore();
  });

  it("disables Continue up front with explanation on non-loopback HTTP HOST_API without firing a request", () => {
    renderDialog({
      initialProvider: "google",
      apiBaseOverride: "http://192.168.1.50:3000",
    });
    expect(
      screen.getByTestId("pool-oauth-https-required-alert"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("pool-start-oauth-btn")).toBeDisabled();
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("allows loopback HTTP and public HTTPS HOST_API and opens Custom OAuth Client form for unconfigured Google", async () => {
    expect(
      isBrowserOAuthCallbackSupported("http://127.0.0.1:3000/agentcc/account-pools/oauth/callback"),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported("https://app.example.com/agentcc/account-pools/oauth/callback"),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported("http://10.0.0.5:3000/agentcc/account-pools/oauth/callback"),
    ).toBe(false);

    renderDialog({
      initialProvider: "google",
      apiBaseOverride: "https://app.example.com",
      oauthClientConfigs: [],
    });
    expect(screen.queryByTestId("pool-oauth-https-required-alert")).toBeNull();
    expect(screen.getByTestId("pool-start-oauth-btn")).not.toBeDisabled();

    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

    // Opens Custom OAuth Client form, never calls broken start without client_id
    expect(
      screen.getByTestId("pool-oauth-client-id-input"),
    ).toBeVisible();
    expect(
      screen.getByText(/No OAuth Client ID is configured for Google Gemini/i),
    ).toBeInTheDocument();
    expect(mockPost).not.toHaveBeenCalled();
  });

  it("reaches Google consent screen when a Custom OAuth Client is configured on HTTPS HOST_API", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        provider: "google-oauth",
        state: "google-state-1",
        authorization_url:
          "https://accounts.google.com/o/oauth2/v2/auth?client_id=google-cid-1&state=google-state-1",
        code_challenge_method: "S256",
      },
    });

    renderDialog({
      initialProvider: "google",
      apiBaseOverride: "https://app.example.com",
      oauthClientConfigs: [
        { provider: "google-oauth", client_id: "google-cid-1", configured: true },
      ],
    });

    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "google-oauth",
          client_id: "google-cid-1",
          redirect_uri: "https://app.example.com/agentcc/account-pools/oauth/callback",
        }),
        expect.any(Object),
      );
    });
    expect(await screen.findByTestId("pool-oauth-session-ready")).toBeInTheDocument();
    expect(
      screen.getByText(/accounts\.google\.com\/o\/oauth2\/v2\/auth/),
    ).toBeInTheDocument();
  });

  it("allows OpenRouter PKCE sign-in without a client_id", async () => {
    mockPost.mockResolvedValueOnce({
      data: {
        provider: "openrouter-oauth",
        state: "or-state-1",
        authorization_url:
          "https://openrouter.ai/auth?callback_url=https%3A%2F%2Fapp.example.com%2Fagentcc%2Faccount-pools%2Foauth%2Fcallback&code_challenge=abc",
        code_challenge_method: "S256",
      },
    });

    renderDialog({
      initialProvider: "openrouter",
      apiBaseOverride: "https://app.example.com",
      oauthClientConfigs: [],
    });

    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "openrouter-oauth",
        }),
        expect.any(Object),
      );
    });
    expect(await screen.findByTestId("pool-oauth-session-ready")).toBeInTheDocument();
    expect(screen.getByText(/openrouter\.ai\/auth/)).toBeInTheDocument();
  });

  it("maps raw gateway invalid input errors to readable user-facing copy", () => {
    const redirectMsg = extractPoolError({
      response: {
        data: {
          error: {
            message: "invalid input: redirect_uri must use https and a public host",
          },
        },
      },
    });
    expect(redirectMsg.toLowerCase()).not.toContain("invalid input:");
    expect(redirectMsg).toContain("public HTTPS HOST_API");

    const genericMsg = extractPoolError({
      error: { message: "invalid input: scope must be personal or workspace_pool" },
    });
    expect(genericMsg).toBe("Scope must be personal or workspace_pool");
  });
});
