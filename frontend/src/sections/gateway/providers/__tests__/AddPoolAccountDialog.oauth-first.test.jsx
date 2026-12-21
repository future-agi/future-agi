import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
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
    for (const providerId of [
      "anthropic",
      "openai",
      "google",
      "github",
      "devin",
      "meta",
      "custom",
    ]) {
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
    expect(claude.cliCommand).toBeUndefined();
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
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
      unmount();

      // Path 2: startOAuth rejects with oauth_client_not_configured and no message
      mockPost.mockRejectedValueOnce({
        response: { data: { error: { code: "oauth_client_not_configured" } } },
      });
      renderDialog({ initialProvider: "google" });
      fireEvent.click(screen.getByTestId("pool-start-oauth-btn"));
      expect(await screen.findByText(expectedMessage)).toBeInTheDocument();
    } finally {
      Object.defineProperty(window, "location", {
        configurable: true,
        value: origLocation,
      });
    }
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
});
