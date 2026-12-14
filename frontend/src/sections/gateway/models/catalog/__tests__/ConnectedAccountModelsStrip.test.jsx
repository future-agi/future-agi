import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

const mockEnqueueSnackbar = vi.fn();
const mockMutateAsync = vi.fn();
let mockModelsData = { models: [], last_refreshed_at: null };

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("src/routes/components", () => ({
  RouterLink: React.forwardRef(function MockRouterLink(props, ref) {
    return <a ref={ref} {...props} />;
  }),
}));

vi.mock("../../../providers/hooks/useAccountPools", () => ({
  extractPoolError: (err, fallback) => err?.message || fallback,
  useAccountPoolModels: () => ({ data: mockModelsData, isLoading: false }),
  useRefreshPoolModels: () => ({
    mutateAsync: (...args) => mockMutateAsync(...args),
    isPending: false,
  }),
}));

import ConnectedAccountModelsStrip from "../ConnectedAccountModelsStrip";

describe("ConnectedAccountModelsStrip model refresh feedback", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockModelsData = { models: [], last_refreshed_at: null };
  });

  it("never shows a success toast when a non-admin member refreshes accounts they do not manage", async () => {
    mockModelsData = {
      models: [{ id: "gpt-5", provider: "openai" }],
      last_refreshed_at: null,
    };
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0,
      live_failed: 0,
      static_fallback_count: 0,
      skipped_count: 1,
      model_count: 12,
      live_model_count: 0,
      connected_provider_count: 1,
      last_refreshed_at: null,
    });

    render(<ConnectedAccountModelsStrip />);
    fireEvent.click(screen.getByTestId("models-refresh-list-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toMatch(/nothing refreshed/i);
    expect(opts.variant).not.toBe("success");
  });

  it("reports Codex-only static fallback as default list, not synced", async () => {
    mockModelsData = {
      models: [{ id: "codex-mini-latest", provider: "openai-codex" }],
      last_refreshed_at: null,
    };
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0,
      live_failed: 0,
      static_fallback_count: 6,
      skipped_count: 0,
      model_count: 6,
      live_model_count: 0,
      connected_provider_count: 1,
      last_refreshed_at: null,
    });

    render(<ConnectedAccountModelsStrip />);
    fireEvent.click(screen.getByTestId("models-refresh-list-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toContain("default list, not synced");
    expect(opts.variant).toBe("info");
    expect(screen.getByText(/Not synced yet/i)).toBeTruthy();
  });

  it("reports live_model_count and connected_provider_count on live refresh rather than total catalog model_count", async () => {
    mockModelsData = {
      models: [{ id: "gpt-5", provider: "openai" }],
      last_refreshed_at: null,
    };
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 2,
      live_failed: 0,
      static_fallback_count: 0,
      skipped_count: 0,
      model_count: 58,
      live_model_count: 14,
      connected_provider_count: 2,
      last_refreshed_at: "2026-12-14T00:10:00Z",
    });

    render(<ConnectedAccountModelsStrip />);
    fireEvent.click(screen.getByTestId("models-refresh-list-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toContain("14 live models across 2 providers");
    expect(message).not.toContain("58");
    expect(opts.variant).toBe("success");
  });

  it("shows empty-workspace message when no accounts are connected", async () => {
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0,
      live_failed: 0,
      static_fallback_count: 0,
      skipped_count: 0,
      model_count: 0,
      live_model_count: 0,
      connected_provider_count: 0,
      last_refreshed_at: null,
    });

    render(<ConnectedAccountModelsStrip />);
    fireEvent.click(screen.getByTestId("models-refresh-list-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toBe("No connected OAuth subscriptions to sync models from");
    expect(opts.variant).toBe("info");
  });
});
