import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import AddPoolAccountDialog from "../AddPoolAccountDialog";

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

describe("AddPoolAccountDialog (Vorflex OAuth-First)", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockPost.mockResolvedValue({ data: { id: "pool_1" } });
  });

  it("defaults Anthropic to OAuth Subscription (Recommended), never API Key", () => {
    renderDialog({ initialProvider: "anthropic" });
    const oauthTab = screen.getByTestId("pool-tab-oauth2");
    const apiTab = screen.getByTestId("pool-tab-api-key");
    expect(oauthTab).toHaveAttribute("aria-selected", "true");
    expect(apiTab).toHaveAttribute("aria-selected", "false");
    expect(screen.getByTestId("pool-start-oauth-btn")).toHaveTextContent(
      "Continue with Anthropic OAuth",
    );
  });

  it("defaults API-key-only providers (DeepSeek) to API Key and disables OAuth tab", () => {
    renderDialog({ initialProvider: "deepseek" });
    const oauthTab = screen.getByTestId("pool-tab-oauth2");
    const apiTab = screen.getByTestId("pool-tab-api-key");
    expect(oauthTab).toBeDisabled();
    expect(apiTab).toHaveAttribute("aria-selected", "true");
  });

  it("submits CLI / OAuth token with auth_type=oauth and oauth_access_token", async () => {
    renderDialog({ initialProvider: "anthropic" });
    fireEvent.change(screen.getByTestId("pool-oauth-access-token-input"), {
      target: { value: "oa_setup_token_secret_123" },
    });
    fireEvent.click(screen.getByTestId("pool-submit-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools",
        expect.objectContaining({
          provider: "anthropic",
          auth_type: "oauth",
          oauth_access_token: "oa_setup_token_secret_123",
        }),
        expect.any(Object),
      );
    });
  });

  it("saves Workspace OAuth App client_id via /agentcc/account-pools/oauth/client-config", async () => {
    renderDialog({ initialProvider: "anthropic" });
    fireEvent.click(screen.getByTestId("toggle-oauth-client-config-btn"));
    fireEvent.change(screen.getByTestId("pool-oauth-client-id-input"), {
      target: { value: "cid-anthropic-team-42" },
    });
    fireEvent.click(screen.getByTestId("save-oauth-client-config-btn"));

    await waitFor(() => {
      expect(mockPost).toHaveBeenCalledWith(
        "/agentcc/account-pools/oauth/client-config",
        expect.objectContaining({
          provider: "anthropic-oauth",
          client_id: "cid-anthropic-team-42",
        }),
        expect.any(Object),
      );
    });
  });
});
