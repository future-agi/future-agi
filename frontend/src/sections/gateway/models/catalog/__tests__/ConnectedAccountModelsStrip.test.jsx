import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach } from "vitest";

const mockModelsQuery = vi.fn();
const mockPoolsQuery = vi.fn();
const mockMutateAsync = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));
vi.mock("../../../providers/hooks/useAccountPools", () => ({
  POOL_MODELS_ROUTES_AVAILABLE: true,
  extractPoolError: (err, fallback) => err?.message || fallback,
  useAccountPoolModels: (...args) => mockModelsQuery(...args),
  useAccountPools: (...args) => mockPoolsQuery(...args),
  useRefreshPoolModels: () => ({
    mutateAsync: (...args) => mockMutateAsync(...args),
    isPending: false,
  }),
}));

import ConnectedAccountModelsStrip from "../ConnectedAccountModelsStrip";
import { formatChartTime } from "../../../utils/timeZone";

const renderStrip = () =>
  render(
    <MemoryRouter>
      <ConnectedAccountModelsStrip />
    </MemoryRouter>,
  );

describe("ConnectedAccountModelsStrip model refresh feedback", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockPoolsQuery.mockReturnValue({ data: undefined });
    mockModelsQuery.mockReturnValue({
      data: { models: [{ id: "gpt-5", provider: "openai" }] },
      isLoading: false,
    });
  });

  it("reports live sync counts on success", async () => {
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 1,
      live_failed: 0,
      static_fallback_count: 0,
      live_model_count: 12,
      connected_provider_count: 1,
      last_refreshed_at: "2026-12-19T10:00:00Z",
    });

    renderStrip();
    fireEvent.click(screen.getByTestId("models-refresh-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toBe(
      "Model list refreshed (12 live models across 1 provider)",
    );
    expect(opts.variant).toBe("success");
  });

  it("reports static fallback as not synced instead of success", async () => {
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0,
      live_failed: 0,
      static_fallback_count: 6,
      live_model_count: 0,
      connected_provider_count: 1,
    });

    renderStrip();
    fireEvent.click(screen.getByTestId("models-refresh-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toBe(
      "Using default list, not synced (6 models across 1 provider)",
    );
    expect(opts.variant).toBe("info");
  });

  it("renders nothing when no account is connected", () => {
    mockModelsQuery.mockReturnValue({ data: { models: [] }, isLoading: false });
    renderStrip();
    expect(screen.queryByTestId("connected-account-models-strip")).toBeNull();
  });

  it("does not read a failed list as no models", () => {
    mockModelsQuery.mockReturnValue({ data: undefined, isError: true });
    renderStrip();
    expect(screen.getByText("Model list unavailable")).toBeVisible();
  });

  it("reports empty workspace honestly when no OAuth subscriptions are connected", async () => {
    mockModelsQuery.mockReturnValue({ data: undefined, isError: true });
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0,
      live_failed: 0,
      static_fallback_count: 0,
      live_model_count: 0,
      connected_provider_count: 0,
    });

    renderStrip();
    fireEvent.click(screen.getByTestId("models-refresh-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toBe(
      "No connected OAuth subscriptions to sync models from",
    );
    expect(opts.variant).toBe("info");
  });
});

// GET /account-pools/models answers { object, models, data } without a time.
describe("ConnectedAccountModelsStrip last sync", () => {
  const lastSynced = () => screen.getByTestId("models-last-synced").textContent;
  const pools = (data) => mockPoolsQuery.mockReturnValue({ data });
  beforeEach(() => {
    vi.clearAllMocks();
    mockModelsQuery.mockReturnValue({
      data: { models: [{ id: "gpt-5", provider: "openai" }] },
    });
  });

  it("shows the accounts' newest sync on load, with its day", () => {
    pools({
      accounts: [
        { id: "a", last_models_sync_at: "2026-12-19T10:00:00Z" },
        { id: "b", last_models_sync_at: "2026-12-20T11:30:00Z" },
        { id: "c" },
      ],
    });
    renderStrip();
    expect(lastSynced()).toBe(
      `Last synced: ${formatChartTime("2026-12-20T11:30:00Z")}`,
    );
  });

  it("reads the pool's own refresh time too", () => {
    pools({
      accounts: [],
      health: { last_models_refresh_at: "2026-12-21T09:15:00Z" },
    });
    renderStrip();
    expect(lastSynced()).toBe(
      `Last synced: ${formatChartTime("2026-12-21T09:15:00Z")}`,
    );
  });

  it.each([
    undefined,
    { accounts: [{ id: "a", last_models_sync_at: "soon" }] },
  ])("says not synced without a usable time: %j", (data) => {
    pools(data);
    renderStrip();
    expect(lastSynced()).toBe("Last synced: Not synced yet");
  });

  it("claims no sync state while the accounts load", () => {
    mockPoolsQuery.mockReturnValue({ data: undefined, isLoading: true });
    renderStrip();
    expect(screen.queryByTestId("models-last-synced")).toBeNull();
  });

  it.each([
    [[], false],
    [[{ id: "gpt-5", provider: "openai" }], true],
  ])("reads the accounts only with models to show: %j", (models, enabled) => {
    pools(undefined);
    mockModelsQuery.mockReturnValue({ data: { models } });
    renderStrip();
    expect(mockPoolsQuery).toHaveBeenLastCalledWith(
      expect.objectContaining({ enabled }),
    );
  });
});
