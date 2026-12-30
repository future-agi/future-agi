import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HelmetProvider } from "react-helmet-async";
import { BrowserRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "@mui/material/styles";

import AccountPoolsPanel from "../AccountPoolsPanel";
import AddPoolAccountDialog from "../AddPoolAccountDialog";
import ConnectedAccountsPage from "../ConnectedAccountsPage";
import { faTestTheme } from "../../__tests__/faTheme";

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
  endpoints: {},
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: mockSnackbar,
  };
});

vi.mock("../../hooks/useGatewayAdmin", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useGatewayAdmin: () => ({ canEdit: true, isLoading: false }),
  };
});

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
      <ThemeProvider theme={faTestTheme("light")}>{ui}</ThemeProvider>
    </QueryClientProvider>,
  );
}

function renderPageInBrowserRouter(path) {
  window.history.replaceState({}, "", path);
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <HelmetProvider>
      <BrowserRouter>
        <QueryClientProvider client={qc}>
          <ThemeProvider theme={faTestTheme("light")}>
            <ConnectedAccountsPage />
          </ThemeProvider>
        </QueryClientProvider>
      </BrowserRouter>
    </HelmetProvider>,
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
        providers: [],
        logs: [],
        summary: {},
      },
    });
    mockPost.mockResolvedValue({ data: { id: "pool_exchanged" } });
  });

  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: origLocation,
    });
    window.history.replaceState({}, "", "/");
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
      // Google signs in through the workspace's own OAuth app.
      fireEvent.change(screen.getByTestId("pool-oauth-client-id-input"), {
        target: { value: "cid-1" },
      });
      expect(screen.getByTestId("pool-start-oauth-btn")).not.toBeDisabled();
      unmount();
    }
  });

  it("blocks browser OAuth on non-loopback HTTP and private-IP HTTPS while keeping manual and device-flow providers enabled", () => {
    for (const url of [
      "http://staging.example.com/dashboard/gateway/accounts",
      "https://10.0.0.12/dashboard/gateway/accounts",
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

      for (const providerId of ["anthropic", "openai", "github", "xai"]) {
        const enabled = renderWithProviders(
          <AddPoolAccountDialog
            open
            onClose={vi.fn()}
            initialProvider={providerId}
          />,
        );
        expect(
          screen.queryByTestId("oauth-http-warning"),
        ).not.toBeInTheDocument();
        expect(screen.getByTestId("pool-start-oauth-btn")).not.toBeDisabled();
        enabled.unmount();
      }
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
    expect(screen.getByText("Custom OAuth ready")).toBeInTheDocument();
  });

  it("surfaces server-side ?oauth=connected and ?oauth=error redirects via BrowserRouter without replaying on tab switches", async () => {
    const user = userEvent.setup();
    const first = renderPageInBrowserRouter(
      "/dashboard/gateway/accounts?oauth=connected",
    );

    expect(
      await screen.findByTestId("oauth-callback-notice"),
    ).toHaveTextContent("Connected account OAuth sign-in completed.");
    expect(mockSnackbar).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });

    await user.click(screen.getByTestId("connected-accounts-tab-usage"));
    await waitFor(() => {
      expect(window.location.search).toBe("?tab=usage");
    });

    await user.click(screen.getByTestId("connected-accounts-tab-accounts"));
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    expect(
      screen.queryByTestId("oauth-callback-notice"),
    ).not.toBeInTheDocument();
    expect(mockSnackbar).toHaveBeenCalledTimes(1);
    first.unmount();

    mockSnackbar.mockClear();
    const second = renderPageInBrowserRouter(
      "/dashboard/gateway/accounts?oauth=error",
    );
    expect(
      await screen.findByTestId("oauth-callback-notice"),
    ).toHaveTextContent("OAuth sign-in did not complete. Please try again.");
    expect(mockSnackbar).toHaveBeenCalledWith(
      "OAuth sign-in did not complete. Please try again.",
      { variant: "error" },
    );
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    second.unmount();
  });

  it("exchanges direct ?code=&state= callback once after 150ms latency, shows success notice, and keeps params cleared across tab switches", async () => {
    const user = userEvent.setup();
    mockPost.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          setTimeout(() => resolve({ data: { id: "pool_exchanged" } }), 150);
        }),
    );

    const view = renderPageInBrowserRouter(
      "/dashboard/gateway/accounts?code=c9&state=s9",
    );

    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledTimes(1);
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/exchange",
        expect.objectContaining({
          code: "c9",
          state: "s9",
        }),
        expect.any(Object),
      );
    });

    expect(
      await screen.findByTestId("oauth-callback-notice"),
    ).toHaveTextContent("Connected account OAuth sign-in completed.");
    expect(mockSnackbar).toHaveBeenCalledWith(
      "Connected account OAuth sign-in completed.",
      { variant: "success" },
    );

    await user.click(screen.getByTestId("connected-accounts-tab-usage"));
    await waitFor(() => {
      expect(window.location.search).toBe("?tab=usage");
    });

    await user.click(screen.getByTestId("connected-accounts-tab-accounts"));
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    expect(mockPost).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("shows error notice and snackbar when direct ?code=&state= exchange rejects after 150ms latency", async () => {
    mockPost.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          setTimeout(
            () =>
              reject({
                response: {
                  data: {
                    error: {
                      message: "invalid input: OAuth state expired",
                    },
                  },
                },
              }),
            150,
          );
        }),
    );

    const view = renderPageInBrowserRouter(
      "/dashboard/gateway/accounts?code=pkce_bad&state=st_old",
    );

    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    expect(
      await screen.findByTestId("oauth-callback-notice"),
    ).toHaveTextContent("OAuth state expired");
    expect(mockSnackbar).toHaveBeenCalledWith("OAuth state expired", {
      variant: "error",
    });
    expect(mockPost).toHaveBeenCalledTimes(1);
    view.unmount();
  });

  it("clears orphan ?code= without state through BrowserRouter without posting an exchange", async () => {
    const user = userEvent.setup();
    const view = renderPageInBrowserRouter(
      "/dashboard/gateway/accounts?code=orphan_only&tab=accounts",
    );

    await waitFor(() => {
      expect(window.location.search).toBe("?tab=accounts");
    });
    expect(mockPost).not.toHaveBeenCalled();
    expect(
      screen.queryByTestId("oauth-callback-notice"),
    ).not.toBeInTheDocument();

    await user.click(screen.getByTestId("connected-accounts-tab-usage"));
    await waitFor(() => {
      expect(window.location.search).toBe("?tab=usage");
    });
    view.unmount();
  });

  it("surfaces direct provider ?error= callbacks without posting an exchange", async () => {
    const view = renderPageInBrowserRouter(
      "/dashboard/gateway/accounts?error=access_denied&error_description=User+cancelled",
    );
    expect(
      await screen.findByTestId("oauth-callback-notice"),
    ).toHaveTextContent("User cancelled");
    expect(mockSnackbar).toHaveBeenCalledWith("User cancelled", {
      variant: "error",
    });
    await waitFor(() => {
      expect(window.location.search).toBe("");
    });
    expect(mockPost).not.toHaveBeenCalled();
    view.unmount();
  });

  it("falls back cleanly when AccountPoolsPanel is rendered outside a Router", async () => {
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
    } finally {
      replaceSpy.mockRestore();
    }
  });
});
