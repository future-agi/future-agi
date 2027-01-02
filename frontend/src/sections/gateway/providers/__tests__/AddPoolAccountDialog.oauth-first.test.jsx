import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import AddPoolAccountDialog from "../AddPoolAccountDialog";
import {
  OAUTH_SUBSCRIPTION_PROVIDERS,
  OFFICIAL_16_PROVIDERS,
  VENDOR_CLI_SUBSCRIPTION_TOKEN_COMMANDS,
  isSupportedOmegaCliLoginCommand,
} from "../providerBrands";

const { mockPost, mockPut } = vi.hoisted(() => ({
  mockPost: vi.fn(),
  mockPut: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    post: mockPost,
    put: mockPut,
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

const enterClientId = (value = "cid-workspace-1") =>
  fireEvent.change(screen.getByTestId("pool-oauth-client-id-input"), {
    target: { value },
  });

describe("AddPoolAccountDialog (Vorflux OAuth-Only 2-Step Modal)", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockPost.mockResolvedValue({ data: { id: "pool_1" } });
    mockPut.mockReset();
    mockPut.mockResolvedValue({ data: { provider: "anthropic-oauth" } });
  });

  it("renders minimal 2-step OAuth sign-in with ZERO API key tab or input", () => {
    renderDialog({ initialProvider: "anthropic" });
    expect(screen.getByText("Connect Claude (Pro / Max)")).toBeInTheDocument();
    expect(
      screen.getByTestId("pool-scope-option-workspace_pool"),
    ).toHaveTextContent("Team shared pool");
    expect(screen.getByTestId("pool-scope-option-personal")).toHaveTextContent(
      "Personal (Only me)",
    );
    expect(screen.getByTestId("pool-start-oauth-btn")).toHaveTextContent(
      "Continue to Claude sign-in",
    );
    // Strictly zero API key tabs or inputs
    expect(screen.queryByTestId("pool-tab-api-key")).toBeNull();
    expect(screen.queryByTestId("pool-api-key-input")).toBeNull();
    expect(screen.queryByText(/Add API Key/i)).toBeNull();
  });

  it("falls back to first OAuth provider if an API-key-only provider id is passed", () => {
    renderDialog({ initialProvider: "deepseek" });
    expect(screen.getByText("Connect Claude (Pro / Max)")).toBeInTheDocument();
    expect(screen.queryByTestId("pool-api-key-input")).toBeNull();
  });

  it("hides Connect via Terminal / CLI when a provider has no supported CLI subscription handoff", () => {
    for (const providerId of ["openai", "google", "github", "custom"]) {
      const view = renderDialog({ initialProvider: providerId });
      expect(screen.queryByTestId("toggle-cli-connect-btn")).toBeNull();
      expect(screen.queryByTestId("pool-cli-command")).toBeNull();
      view.unmount();
    }
  });

  it("ensures every defined cliCommand across providerBrands maps to a supported Omega CLI vendor and flag set", () => {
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
    expect(
      isSupportedOmegaCliLoginCommand(
        "omega login google --gateway https://gw.example",
      ),
    ).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login github")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login devin")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login meta")).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("omega login google --oauth")).toBe(
      true,
    );
    expect(isSupportedOmegaCliLoginCommand("claude setup-token")).toBe(true);
    expect(
      isSupportedOmegaCliLoginCommand(
        "claude setup-token --gateway https://gw.example",
      ),
    ).toBe(false);
    expect(isSupportedOmegaCliLoginCommand("claude login")).toBe(false);
  });

  it("only shows pool CLI commands that print a subscription token to paste", () => {
    // The pool dialog reads OAUTH_SUBSCRIPTION_PROVIDERS. Any command it shows
    // must print a subscription token, so `omega login claude` (Anthropic
    // Console API key) and `omega login codex` (API-key login) are rejected.
    for (const provider of OAUTH_SUBSCRIPTION_PROVIDERS) {
      if (provider.cliCommand != null) {
        expect(
          VENDOR_CLI_SUBSCRIPTION_TOKEN_COMMANDS,
          `${provider.id}: ${provider.cliCommand}`,
        ).toContain(provider.cliCommand);
      }
    }
    expect(VENDOR_CLI_SUBSCRIPTION_TOKEN_COMMANDS).not.toContain(
      "omega login claude",
    );
    expect(VENDOR_CLI_SUBSCRIPTION_TOKEN_COMMANDS).not.toContain(
      "omega login codex",
    );
    const claude = OAUTH_SUBSCRIPTION_PROVIDERS.find(
      (p) => p.id === "anthropic",
    );
    expect(claude.cliCommand).toBe("claude setup-token");
  });

  it("saves Custom OAuth Client via /agentcc/account-pools/oauth/client-config and resets on provider switch", async () => {
    renderDialog({ initialProvider: "anthropic" });
    fireEvent.click(screen.getByTestId("toggle-oauth-client-config-btn"));
    fireEvent.change(screen.getByTestId("pool-oauth-client-id-input"), {
      target: { value: "cid-anthropic-team-42" },
    });
    fireEvent.change(screen.getByTestId("pool-oauth-client-secret-input"), {
      target: { value: "sec-temp-1" },
    });
    fireEvent.click(screen.getByTestId("save-oauth-client-config-btn"));

    await waitFor(() => {
      expect(mockPut).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/client-config",
        expect.objectContaining({
          provider: "anthropic-oauth",
          client_id: "cid-anthropic-team-42",
        }),
        expect.any(Object),
      );
    });

    // Switch provider -> Client ID & Secret reset cleanly
    fireEvent.change(screen.getByTestId("pool-provider-select"), {
      target: { value: "openai" },
    });
    expect(screen.getByTestId("pool-oauth-client-id-input")).toHaveValue("");
    expect(screen.getByTestId("pool-oauth-client-secret-input")).toHaveValue(
      "",
    );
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
      "Sign in with OpenAI Codex",
    );

    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "openai-codex",
          redirect_uri: undefined,
        }),
        expect.objectContaining({ withCredentials: true }),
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

  it("supports Claude built-in PKCE sign-in with code#state paste exchange and state mismatch guard", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    const onClose = vi.fn();
    mockPost
      .mockResolvedValueOnce({
        data: {
          provider: "anthropic-oauth",
          state: "claude-state-123",
          redirect_uri: "https://console.anthropic.com/oauth/code/callback",
          needs_manual_callback: true,
          authorization_url:
            "https://claude.ai/oauth/authorize?client_id=test-claude-client-id&state=claude-state-123",
          code_challenge_method: "S256",
        },
      })
      .mockResolvedValueOnce({
        data: {
          provider: "anthropic-oauth",
          state: "claude-state-123",
          account: { id: "pool_claude_1", provider: "anthropic" },
        },
      });

    try {
      renderDialog({ initialProvider: "anthropic", onClose });
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

      await waitFor(() => {
        expect(mockPost).toHaveBeenCalledWith(
          "/agentcc/account-pools/oauth/start",
          expect.objectContaining({
            provider: "anthropic-oauth",
            redirect_uri: undefined,
          }),
          expect.objectContaining({ withCredentials: true }),
        );
      });
      expect(openSpy).toHaveBeenCalledWith(
        expect.stringContaining("https://claude.ai/oauth/authorize"),
        "_blank",
        "noopener,noreferrer",
      );

      expect(
        await screen.findByTestId("pool-codex-callback-paste"),
      ).toHaveTextContent("code#state");
      expect(
        screen.getByTestId("pool-complete-codex-signin-btn"),
      ).toHaveTextContent("Complete Claude sign-in");

      const pasteInput = screen.getByTestId("pool-oauth-callback-url-input");
      // Session replay keeps only an empty box for the sign-in code.
      expect(
        pasteInput.closest("[data-sentry-block].ph-no-capture"),
      ).not.toBeNull();
      fireEvent.change(pasteInput, {
        target: { value: "claude_code_99#wrong-state" },
      });
      fireEvent.click(screen.getByTestId("pool-complete-codex-signin-btn"));

      expect(
        await screen.findByText(
          "The pasted authentication state does not match this sign-in session. Start sign-in again.",
        ),
      ).toBeInTheDocument();
      expect(mockPost).toHaveBeenCalledTimes(1);

      fireEvent.change(pasteInput, {
        target: { value: "claude_code_99#claude-state-123" },
      });
      fireEvent.click(screen.getByTestId("pool-complete-codex-signin-btn"));

      await waitFor(() => {
        expect(mockPost).toHaveBeenCalledWith(
          "/agentcc/account-pools/oauth/exchange",
          {
            code: "claude_code_99",
            state: "claude-state-123",
          },
          expect.any(Object),
        );
      });
      expect(onClose).toHaveBeenCalled();
    } finally {
      openSpy.mockRestore();
    }
  });

  it("sends callback redirect_uri and client_id for Claude when a Custom OAuth Client is saved", async () => {
    const openSpy = vi.spyOn(window, "open").mockImplementation(() => null);
    mockPost.mockResolvedValueOnce({
      data: {
        provider: "anthropic-oauth",
        state: "claude-custom-state",
        redirect_uri:
          "https://app.example.test/agentcc/account-pools/oauth/callback",
        authorization_url:
          "https://claude.ai/oauth/authorize?client_id=cid-anthropic-custom-9&state=claude-custom-state",
        code_challenge_method: "S256",
      },
    });

    try {
      renderDialog({
        initialProvider: "anthropic",
        oauthClientConfigs: [
          {
            provider: "anthropic-oauth",
            client_id: "cid-anthropic-custom-9",
            configured: true,
          },
        ],
      });

      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

      await waitFor(() => {
        expect(mockPost).toHaveBeenCalledWith(
          "/agentcc/account-pools/oauth/start",
          expect.objectContaining({
            provider: "anthropic-oauth",
            client_id: "cid-anthropic-custom-9",
            redirect_uri: expect.stringContaining(
              "/agentcc/account-pools/oauth/callback",
            ),
          }),
          expect.objectContaining({ withCredentials: true }),
        );
      });
      expect(
        await screen.findByTestId("pool-oauth-session-ready"),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("pool-codex-callback-paste")).toBeNull();
      expect(openSpy).not.toHaveBeenCalled();
    } finally {
      openSpy.mockRestore();
    }
  });

  it("uses the same workspace OAuth Client ID subject and next step for both missing-client paths", async () => {
    const origLocation = window.location;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: new URL("https://app.example.test/dashboard/gateway/accounts"),
    });
    try {
      const expectedMessage =
        "No workspace OAuth Client ID is configured for Google Gemini yet — add a Custom OAuth Client below.";

      // Path 1: authorization_url returned without client_id
      mockPost.mockResolvedValueOnce({
        data: {
          provider: "google",
          authorization_url:
            "https://accounts.google.com/o/oauth2/v2/auth?state=s1",
        },
      });
      const { unmount } = renderDialog({ initialProvider: "google" });
      enterClientId();
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
      unmount();

      // Path 2: startOAuth rejects with oauth_client_not_configured and no message
      mockPost.mockRejectedValueOnce({
        response: { data: { error: { code: "oauth_client_not_configured" } } },
      });
      renderDialog({ initialProvider: "google" });
      enterClientId();
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: origLocation,
      });
    }
  });

  it("names what a gateway without a writable account store needs", async () => {
    // The gateway's 503 (accountpool/handlers.go, ErrStoreUnavailable) as
    // AccountPoolsOAuthStartView passes it on and src/utils/axios.js rejects it.
    const message =
      "This gateway has no writable place to keep connected accounts. Set GATEWAY_POOL_STORE_PATH to a file it can write, or connect Redis, then restart it.";
    mockPost.mockRejectedValueOnce({
      error: {
        code: "pool_store_unavailable",
        message,
        type: "account_pool_error",
      },
      statusCode: 503,
      transportCode: "ERR_BAD_RESPONSE",
    });
    renderDialog({ initialProvider: "anthropic" });
    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
    expect(await screen.findByText(message)).toBeInTheDocument();
  });

  it("defaults to personal scope and locks Team Shared Pool and OAuth client save when canEdit=false", async () => {
    renderDialog({ initialProvider: "codex", canEdit: false });

    const personalCard = screen.getByTestId("pool-scope-option-personal");
    const teamCard = screen.getByTestId("pool-scope-option-workspace_pool");
    expect(personalCard).toHaveAttribute("aria-pressed", "true");
    expect(teamCard).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(teamCard);
    expect(personalCard).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "openai-codex",
          scope: "personal",
        }),
        expect.any(Object),
      );
    });

    fireEvent.click(screen.getByTestId("toggle-oauth-client-config-btn"));
    fireEvent.change(screen.getByTestId("pool-oauth-client-id-input"), {
      target: { value: "cid-member-should-not-save" },
    });
    expect(screen.getByTestId("save-oauth-client-config-btn")).toBeDisabled();
  });

  it("supports RFC 8628 device-code sign-in polling with authorization_pending, slow_down, and completion", async () => {
    vi.useFakeTimers();
    const onClose = vi.fn();
    mockPost
      .mockResolvedValueOnce({
        data: {
          provider: "github-models",
          flow: "device_code",
          state: "dev-state-1",
          user_code: "WDJB-MJHT",
          verification_uri: "https://github.com/login/device",
          interval: 2,
          expires_in: 900,
        },
      })
      .mockResolvedValueOnce({
        data: {
          pending: true,
          status: "authorization_pending",
          state: "dev-state-1",
        },
      })
      .mockResolvedValueOnce({
        data: {
          pending: true,
          status: "slow_down",
          state: "dev-state-1",
        },
      })
      .mockResolvedValueOnce({
        data: {
          provider: "github-models",
          state: "dev-state-1",
          account: { id: "pool_gh_1", provider: "github" },
        },
      });

    try {
      renderDialog({ initialProvider: "github", onClose });
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });

      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "github-models",
          redirect_uri: undefined,
        }),
        expect.objectContaining({ withCredentials: true }),
      );
      expect(screen.getByTestId("pool-device-flow-box")).toBeInTheDocument();
      expect(screen.getByTestId("pool-device-user-code")).toHaveTextContent(
        "WDJB-MJHT",
      );
      expect(screen.getByTestId("pool-device-open-btn")).toHaveAttribute(
        "href",
        "https://github.com/login/device",
      );
      expect(screen.queryByTestId("pool-codex-callback-paste")).toBeNull();
      expect(screen.queryByTestId("pool-oauth-session-ready")).toBeNull();

      // First poll at 2s -> authorization_pending
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(mockPost).toHaveBeenCalledTimes(2);
      expect(mockPost).toHaveBeenLastCalledWith(
        "/agentcc/account-pools/oauth/exchange",
        { state: "dev-state-1" },
        expect.any(Object),
      );
      expect(onClose).not.toHaveBeenCalled();

      // Second poll at +2s -> slow_down (bumps interval from 2s to 7s)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(mockPost).toHaveBeenCalledTimes(3);
      expect(onClose).not.toHaveBeenCalled();

      // Should not fire early at 5s after slow_down
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(mockPost).toHaveBeenCalledTimes(3);

      // Fires at 7s after slow_down and completes
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(mockPost).toHaveBeenCalledTimes(4);
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops device-code polling and displays error on oauth_expired_token", async () => {
    vi.useFakeTimers();
    mockPost
      .mockResolvedValueOnce({
        data: {
          provider: "xai-oauth",
          flow: "device_code",
          state: "xai-state-expired",
          user_code: "XAI-9999",
          verification_uri: "https://accounts.x.ai/device",
          interval: 2,
          expires_in: 300,
        },
      })
      .mockRejectedValueOnce({
        response: {
          data: {
            error: {
              code: "oauth_expired_token",
              message:
                "Device authorization code expired. Start sign-in again.",
            },
          },
        },
      });

    try {
      renderDialog({ initialProvider: "xai" });
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });

      expect(screen.getByTestId("pool-device-user-code")).toHaveTextContent(
        "XAI-9999",
      );

      // Trigger manual check immediately
      fireEvent.click(screen.getByTestId("pool-device-check-btn"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });

      expect(
        screen.getByText(
          "Device authorization code expired. Start sign-in again.",
        ),
      ).toBeInTheDocument();
      expect(screen.getByTestId("pool-device-check-btn")).toBeDisabled();

      // Ensure polling stopped and no further calls happen
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      expect(mockPost).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("retries transient 5xx errors during Device Flow polling before completing", async () => {
    vi.useFakeTimers();
    mockPost
      .mockResolvedValueOnce({
        data: {
          flow: "device_code",
          provider: "xai-oauth",
          state: "dev-state-retry",
          user_code: "RETRY-42",
          verification_uri: "https://auth.x.ai/device",
          interval: 5,
          expires_in: 300,
        },
      })
      .mockRejectedValueOnce({
        response: { status: 503, data: { message: "Temporary gateway error" } },
      })
      .mockResolvedValueOnce({
        data: {
          account: { id: "acc-xai-retry", provider: "xai" },
        },
      });

    try {
      const onClose = vi.fn();
      renderDialog({ initialProvider: "xai", onClose });
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });

      // First scheduled poll hits 503 — must keep polling instead of terminating
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(mockPost).toHaveBeenCalledTimes(2);
      expect(onClose).not.toHaveBeenCalled();
      expect(
        screen.getByText(/Temporary connection issue.*attempt 1\/3/),
      ).toBeInTheDocument();

      // Next scheduled poll succeeds and closes dialog
      await act(async () => {
        await vi.advanceTimersByTimeAsync(5000);
      });
      expect(mockPost).toHaveBeenCalledTimes(3);
      expect(onClose).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("passes optional base_url for Azure Entra ID and Custom OIDC start requests", async () => {
    for (const [providerId, oauthProvider, baseUrl] of [
      ["azure", "azure-entra", "https://my-resource.openai.azure.com"],
      ["custom", "custom-oidc", "https://api.example.com/v1"],
    ]) {
      mockPost.mockResolvedValueOnce({
        data: {
          provider: oauthProvider,
          authorization_url: `https://idp.example.com/authorize?client_id=cid-${providerId}&state=s-${providerId}`,
          code_challenge_method: "S256",
        },
      });
      const view = renderDialog({ initialProvider: providerId });
      enterClientId();
      fireEvent.change(screen.getByTestId("pool-custom-base-url-input"), {
        target: { value: baseUrl },
      });
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));

      await waitFor(() => {
        expect(mockPost).toHaveBeenLastCalledWith(
          "/agentcc/account-pools/oauth/start",
          expect.objectContaining({
            provider: oauthProvider,
            base_url: baseUrl,
          }),
          expect.objectContaining({ withCredentials: true }),
        );
      });
      view.unmount();
    }
  });

  it("asks for the OAuth app before sign-in, and not once one is saved", () => {
    const view = renderDialog({ initialProvider: "google" });
    const start = screen.getByTestId("pool-start-oauth-btn");
    expect(start).toBeDisabled();
    expect(screen.getByTestId("oauth-client-required")).toHaveTextContent(
      "Google Gemini sign-in uses your own OAuth app.",
    );
    enterClientId();
    expect(start).toBeEnabled();
    expect(screen.queryByTestId("oauth-client-required")).toBeNull();
    view.unmount();

    renderDialog({
      initialProvider: "google",
      oauthClientConfigs: [
        { provider: "google-oauth", client_id: "cid-saved", configured: true },
      ],
    });
    expect(screen.queryByTestId("oauth-client-required")).toBeNull();
    // The server has no route to remove it, so nothing offers that.
    expect(screen.queryByTestId("delete-oauth-client-config-btn")).toBeNull();
  });

  it("keeps Codex personal until the pool policy lets the team share it", async () => {
    mockPost.mockResolvedValue({ data: {} });
    const view = renderDialog({ initialProvider: "anthropic" });
    const team = () => screen.getByTestId("pool-scope-option-workspace_pool");
    expect(team()).toHaveAttribute("aria-pressed", "true");
    fireEvent.change(screen.getByTestId("pool-provider-select"), {
      target: { value: "openai" },
    });
    expect(team()).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByTestId("codex-sharing-hint")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
    await waitFor(() =>
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/start",
        expect.objectContaining({
          provider: "openai-codex",
          scope: "personal",
        }),
        expect.anything(),
      ),
    );
    view.unmount();

    renderDialog({ initialProvider: "openai", allowSharedCodex: true });
    expect(team()).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByTestId("codex-sharing-hint")).toBeNull();
  });
});
