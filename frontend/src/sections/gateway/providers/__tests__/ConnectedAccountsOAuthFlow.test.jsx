import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import AccountPoolsPanel from "../AccountPoolsPanel";
import AddPoolAccountDialog from "../AddPoolAccountDialog";

const { mockGet, mockPost, mockPut, mockSnackbar } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockPut: vi.fn(),
  mockSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mockGet,
    post: mockPost,
    put: mockPut,
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: mockSnackbar,
}));

vi.mock("../hooks/useAccountPoolPolicy", () => ({
  default: () => ({
    policy: { allow_shared_codex_subscriptions: false },
    setCodexSharing: vi.fn(),
  }),
}));

function renderWithProviders(ui) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <ThemeProvider theme={createTheme()}>{ui}</ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("Connected Accounts OAuth callback & origin gating", () => {
  const origLocation = window.location;

  const setWindowUrl = (urlStr) => {
    const parsed = new URL(urlStr);
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        href: parsed.href,
        origin: parsed.origin,
        protocol: parsed.protocol,
        host: parsed.host,
        hostname: parsed.hostname,
        port: parsed.port,
        pathname: parsed.pathname,
        search: parsed.search,
        hash: parsed.hash,
      },
    });
  };

  beforeEach(() => {
    mockGet.mockReset();
    mockPost.mockReset();
    mockPut.mockReset();
    mockSnackbar.mockReset();
    mockGet.mockResolvedValue({
      data: {
        accounts: [],
        health: { total_accounts: 0, healthy_accounts: 0 },
        policy: { strategy: "cache_sticky_balanced", fallback_to_byok: true },
        oauth_client_configs: [],
      },
    });
    mockPost.mockResolvedValue({ data: { id: "pool_exchanged" } });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: origLocation,
    });
  });

  it("allows browser OAuth on RFC 8252 loopback http://localhost and http://127.0.0.1", () => {
    for (const url of [
      "http://localhost:3031/dashboard/gateway/accounts",
      "http://127.0.0.1:3031/dashboard/gateway/accounts",
    ]) {
      setWindowUrl(url);
      const { unmount } = renderWithProviders(
        <AddPoolAccountDialog
          open
          onClose={vi.fn()}
          initialProvider="google"
        />,
      );
      expect(
        screen.queryByTestId("oauth-http-warning"),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("pool-start-oauth-btn")).not.toBeDisabled();
      unmount();
    }
  });

  it("blocks non-loopback http:// and private-IP https:// for browser OAuth while keeping OpenAI Codex enabled", () => {
    for (const url of [
      "http://192.168.1.50:3000/dashboard/gateway/accounts",
      "http://app.example.com/dashboard/gateway/accounts",
      "https://10.0.0.5/dashboard/gateway/accounts",
    ]) {
      setWindowUrl(url);
      const { unmount } = renderWithProviders(
        <AddPoolAccountDialog
          open
          onClose={vi.fn()}
          initialProvider="google"
        />,
      );
      expect(screen.getByTestId("oauth-http-warning")).toBeInTheDocument();
      expect(screen.getByTestId("pool-start-oauth-btn")).toBeDisabled();
      unmount();

      const codex = renderWithProviders(
        <AddPoolAccountDialog
          open
          onClose={vi.fn()}
          initialProvider="openai"
        />,
      );
      expect(
        screen.queryByTestId("oauth-http-warning"),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("pool-start-oauth-btn")).not.toBeDisabled();
      codex.unmount();
    }
  });

  it("matches persisted OAuth client configs saved under provider aliases", () => {
    setWindowUrl("https://app.example.com/dashboard/gateway/accounts");
    renderWithProviders(
      <AddPoolAccountDialog
        open
        onClose={vi.fn()}
        initialProvider="github"
        oauthClientConfigs={[
          {
            provider: "github",
            client_id: "gh-alias-client-1",
            configured: true,
          },
        ]}
      />,
    );
    expect(screen.getByText("Custom OAuth Ready")).toBeInTheDocument();
  });

  it("surfaces server-side ?oauth=connected and ?oauth=error redirects and cleans URL params", async () => {
    const replaceSpy = vi
      .spyOn(window.history, "replaceState")
      .mockImplementation(() => {});
    try {
      setWindowUrl(
        "https://app.example.com/dashboard/gateway/accounts?oauth=connected",
      );
      const first = renderWithProviders(<AccountPoolsPanel />);
      expect(
        await screen.findByTestId("oauth-callback-notice"),
      ).toHaveTextContent("Connected account OAuth sign-in completed.");
      expect(replaceSpy).toHaveBeenCalledWith(
        {},
        "",
        "/dashboard/gateway/accounts",
      );
      first.unmount();

      replaceSpy.mockClear();
      setWindowUrl(
        "https://app.example.com/dashboard/gateway/accounts?oauth=error",
      );
      const second = renderWithProviders(<AccountPoolsPanel />);
      expect(
        await screen.findByTestId("oauth-callback-notice"),
      ).toHaveTextContent("OAuth sign-in did not complete. Please try again.");
      expect(replaceSpy).toHaveBeenCalledWith(
        {},
        "",
        "/dashboard/gateway/accounts",
      );
      second.unmount();
    } finally {
      replaceSpy.mockRestore();
    }
  });

  it("exchanges direct ?code=&state= browser callbacks once and translates exchange failures", async () => {
    const replaceSpy = vi
      .spyOn(window.history, "replaceState")
      .mockImplementation(() => {});
    try {
      setWindowUrl(
        "https://app.example.com/dashboard/gateway/accounts?code=pkce_123&state=st_456&tab=accounts",
      );
      const ok = renderWithProviders(<AccountPoolsPanel />);
      await waitFor(() => {
        expect(mockPost).toHaveBeenCalledTimes(1);
        expect(mockPost).toHaveBeenCalledWith(
          "/agentcc/account-pools/oauth/exchange",
          expect.objectContaining({
            code: "pkce_123",
            state: "st_456",
          }),
          expect.any(Object),
        );
      });
      expect(
        await screen.findByTestId("oauth-callback-notice"),
      ).toHaveTextContent("Connected account OAuth sign-in completed.");
      expect(replaceSpy).toHaveBeenCalledWith(
        {},
        "",
        "/dashboard/gateway/accounts?tab=accounts",
      );
      ok.unmount();

      mockPost.mockReset();
      mockPost.mockRejectedValueOnce({
        response: {
          data: {
            error: {
              message: "invalid input: OAuth state expired",
            },
          },
        },
      });
      setWindowUrl(
        "https://app.example.com/dashboard/gateway/accounts?code=pkce_bad&state=st_old",
      );
      const fail = renderWithProviders(<AccountPoolsPanel />);
      expect(
        await screen.findByTestId("oauth-callback-notice"),
      ).toHaveTextContent("OAuth state expired");
      fail.unmount();
    } finally {
      replaceSpy.mockRestore();
    }
  });

  it("surfaces direct provider ?error= callbacks without posting an exchange", async () => {
    const replaceSpy = vi
      .spyOn(window.history, "replaceState")
      .mockImplementation(() => {});
    try {
      setWindowUrl(
        "https://app.example.com/dashboard/gateway/accounts?error=access_denied&error_description=User+cancelled",
      );
      renderWithProviders(<AccountPoolsPanel />);
      expect(
        await screen.findByTestId("oauth-callback-notice"),
      ).toHaveTextContent("User cancelled");
      expect(mockPost).not.toHaveBeenCalled();
    } finally {
      replaceSpy.mockRestore();
    }
  });
});
