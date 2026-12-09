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

describe("AddPoolAccountDialog (Vorflux OAuth-Only 2-Step Modal)", () => {
  beforeEach(() => {
    mockPost.mockReset();
    mockPost.mockResolvedValue({ data: { id: "pool_1" } });
  });

  it("renders minimal 2-step OAuth sign-in with ZERO API key tab or input", () => {
    renderDialog({ initialProvider: "anthropic" });
    expect(screen.getByText("Connect Claude (Pro / Max)")).toBeInTheDocument();
    expect(screen.getByTestId("pool-scope-option-workspace_pool")).toHaveTextContent(
      "Team Shared Pool",
    );
    expect(screen.getByTestId("pool-scope-option-personal")).toHaveTextContent(
      "Personal (Only me)",
    );
    expect(screen.getByTestId("pool-start-oauth-btn")).toHaveTextContent(
      "Continue to Claude Sign-In ↗",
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

  it("expands Terminal / CLI section with omega auth login command and submits CLI OAuth token", async () => {
    renderDialog({ initialProvider: "anthropic" });
    fireEvent.click(screen.getByTestId("toggle-cli-connect-btn"));
    expect(screen.getByTestId("pool-cli-command")).toHaveTextContent(
      "omega auth login claude",
    );

    fireEvent.change(screen.getByTestId("pool-oauth-access-token-input"), {
      target: { value: "oa_setup_token_secret_123" },
    });
    fireEvent.click(screen.getByTestId("pool-submit-cli-token-btn"));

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
      expect(mockPost).toHaveBeenCalledWith(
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
    expect(screen.getByTestId("pool-oauth-client-secret-input")).toHaveValue("");
  });
});
