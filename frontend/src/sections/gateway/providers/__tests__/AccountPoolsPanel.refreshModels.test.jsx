import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const mockPoolsHook = vi.fn();
const mockMutateAsync = vi.fn();
const mockEnqueueSnackbar = vi.fn();
let mockIsAdmin = false;
let mockUser = { id: "member-1" };

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: mockUser, authenticated: true }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: mockIsAdmin }),
}));
vi.mock("../hooks/useAccountPools", () => ({
  default: (...args) => mockPoolsHook(...args),
  extractPoolError: (err, fallback) => err?.message || fallback,
  useRefreshPoolModels: () => ({
    mutateAsync: (...args) => mockMutateAsync(...args),
    isPending: false,
  }),
}));
vi.mock("../hooks/useAccountPoolPolicy", () => ({
  default: () => ({ policy: {}, setCodexSharing: vi.fn() }),
}));

import AccountPoolsPanel from "../AccountPoolsPanel";

const workspaceCodex = {
  id: "acc-ws",
  label: "Team Codex",
  provider: "openai-codex",
  scope: "workspace_pool",
  owner_user_id: "admin-1",
  paused: false,
};

const pools = (accounts) => ({
  accounts,
  loading: false,
  error: null,
  startOAuth: vi.fn(),
  togglePaused: vi.fn(),
  updateAccount: vi.fn(),
  saveOAuthClient: vi.fn(),
  refreshOAuth: vi.fn(),
  removeAccount: vi.fn(),
});

describe("Connected Accounts > Refresh Models", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockIsAdmin = false;
    mockUser = { id: "member-1" };
  });

  it("renders for an admin and reports a Codex-only static list as not synced", async () => {
    mockIsAdmin = true;
    mockUser = { id: "admin-1" };
    mockPoolsHook.mockReturnValue(pools([workspaceCodex]));
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0, live_failed: 0, static_fallback_count: 6, skipped_count: 0,
      live_model_count: 0, connected_provider_count: 1,
    });

    render(<AccountPoolsPanel />);
    fireEvent.click(screen.getByTestId("connected-accounts-refresh-models-btn"));

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toBe("Using default list, not synced (6 models across 1 provider)");
    expect(opts.variant).toBe("info");
  });

  it("is absent for a member who manages no account", () => {
    mockPoolsHook.mockReturnValue(pools([workspaceCodex]));
    render(<AccountPoolsPanel />);
    expect(screen.queryByTestId("connected-accounts-refresh-models-btn")).toBeNull();
  });

  it("renders for a member who owns a personal account", () => {
    mockPoolsHook.mockReturnValue(
      pools([workspaceCodex, { ...workspaceCodex, id: "acc-p", scope: "personal", owner_user_id: "member-1" }]),
    );
    render(<AccountPoolsPanel />);
    expect(screen.getByTestId("connected-accounts-refresh-models-btn")).toBeTruthy();
  });

  it("is absent in an empty workspace", () => {
    mockIsAdmin = true;
    mockPoolsHook.mockReturnValue(pools([]));
    render(<AccountPoolsPanel />);
    expect(screen.queryByTestId("connected-accounts-refresh-models-btn")).toBeNull();
  });
});
