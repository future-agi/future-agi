import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import ConnectedAccountModelsStrip from "../ConnectedAccountModelsStrip";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: api.get, post: api.post },
  };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const MODELS_URL = "/agentcc/account-pools/models";

// GET /agentcc/account-pools/models is the gateway's answer, passed on by
// AccountPoolsModelsView (futureagi/agentcc/views/account_pools.py): ListModels
// in agentcc-gateway/internal/accountpool/handlers.go, PoolModelSummary rows.
const POOL_MODELS = [
  {
    id: "claude-sonnet-4-6",
    provider: "anthropic",
    account_count: 2,
    active_accounts: 1,
    cooling_accounts: 1,
    headroom_pct: 62.5,
    scopes: ["personal", "workspace_pool"],
    auth_types: ["oauth"],
  },
  {
    id: "gpt-5.3-codex",
    provider: "openai-codex",
    account_count: 1,
    active_accounts: 1,
    cooling_accounts: 0,
    headroom_pct: 100,
    scopes: ["workspace_pool"],
    auth_types: ["oauth2"],
  },
];
const listOf = (models) => ({ object: "list", models, data: models });

function renderStrip() {
  const client = new QueryClient({
    // The list read retries once by itself; do not wait for its back-off.
    defaultOptions: { queries: { retryDelay: 1 } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ConnectedAccountModelsStrip />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("ConnectedAccountModelsStrip model list", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("lists the models of the connected accounts", async () => {
    api.get.mockResolvedValue({ data: listOf(POOL_MODELS) });
    renderStrip();

    expect(await screen.findByText("2 models · 2 providers")).toBeVisible();
    expect(
      screen.getByText("claude-sonnet-4-6 · Available via Connected Account"),
    ).toBeVisible();
    expect(
      screen.getByText("gpt-5.3-codex · Available via Connected Account"),
    ).toBeVisible();
    expect(screen.queryByText(/No connected account/)).toBeNull();
    // Marked as retried, so that a refusal never ends the user's session.
    expect(api.get).toHaveBeenCalledWith(
      MODELS_URL,
      expect.objectContaining({ _retry: true }),
    );
  });

  it("says only that there are no models when the list is empty", async () => {
    api.get.mockResolvedValue({ data: listOf([]) });
    renderStrip();

    expect(
      await screen.findByText("No connected account models yet"),
    ).toBeVisible();
    // The accounts may exist (paused, or without models), and the list does
    // not say when it was last synced.
    expect(screen.queryByText("No connected accounts yet")).toBeNull();
    expect(screen.queryByText(/synced/i)).toBeNull();
  });

  it("does not read a failed list as no models", async () => {
    // The answer of a gateway without a Connected Accounts vault
    // (handleAccountPoolUnavailable in routes_account_pools.go).
    api.get.mockRejectedValue({
      statusCode: 503,
      error: {
        code: "pool_unavailable",
        message: "Connected Accounts vault is unavailable on this gateway",
      },
    });
    renderStrip();

    expect(await screen.findByText("Model list unavailable")).toBeVisible();
    expect(screen.queryByText(/No connected account/)).toBeNull();
  });

  it("shows the refreshed list and when it was synced", async () => {
    api.get
      .mockResolvedValueOnce({ data: listOf([]) })
      .mockResolvedValue({ data: listOf(POOL_MODELS) });
    // ModelsRefreshResult in agentcc-gateway/internal/accountpool/types.go.
    api.post.mockResolvedValue({
      data: {
        last_refreshed_at: "2026-12-19T10:00:00Z",
        last_attempt_at: "2026-12-19T10:00:00Z",
        model_count: 2,
        live_model_count: 2,
        static_fallback_count: 0,
        provider_count: 2,
        connected_provider_count: 2,
        live_synced: 2,
        live_failed: 0,
        providers: [],
        models: POOL_MODELS,
      },
    });
    renderStrip();
    await screen.findByText("No connected account models yet");

    await userEvent.click(screen.getByTestId("models-refresh-btn"));

    expect(await screen.findByText("2 models · 2 providers")).toBeVisible();
    expect(await screen.findByTestId("models-last-synced")).toHaveTextContent(
      /^Last synced: \d/,
    );
  });
});
