import React from "react";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";

const mockPoolsQuery = vi.fn();
const mockMutateAsync = vi.fn();
const mockRefreshUsage = vi.fn();
const mockEnqueueSnackbar = vi.fn();

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));
vi.mock("../hooks/useAccountPools", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    extractPoolError: (err, fallback) => err?.message || fallback,
    useAccountPools: (...args) => mockPoolsQuery(...args),
    useAccountPoolModels: () => ({ data: { models: [] }, isLoading: false }),
    useUpdatePoolAccount: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useDeletePoolAccount: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useUpdatePoolPolicy: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useRefreshPoolAccount: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useRefreshPoolUsage: () => ({ mutateAsync: mockRefreshUsage }),
    useRefreshPoolModels: () => ({
      mutateAsync: (...args) => mockMutateAsync(...args),
      isPending: false,
    }),
  };
});
vi.mock("../hooks/useAccountPoolPolicy", () => ({
  default: () => ({ policy: {}, setCodexSharing: vi.fn() }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 3 }),
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import AccountPoolsPanel from "../AccountPoolsPanel";

const workspaceCodex = {
  id: "acc-ws",
  label: "Team Codex",
  provider: "openai-codex",
  auth_type: "oauth",
  scope: "workspace_pool",
  owner_user_id: "admin-1",
  paused: false,
};

const client = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});
const panel = ({ user, canEdit }) => (
  <QueryClientProvider client={client}>
    <AuthContext.Provider value={{ user, authenticated: true }}>
      <AccountPoolsPanel canEdit={canEdit} hideHeader />
    </AuthContext.Provider>
  </QueryClientProvider>
);
const renderPanel = ({ user = { id: "member-1" }, canEdit = false } = {}) =>
  render(panel({ user, canEdit }));

const poolsData = (accounts) => ({
  data: {
    accounts,
    policy: { strategy: "cache_sticky_balanced", fallback_to_byok: true },
    health: {
      total_accounts: accounts.length,
      active_accounts: accounts.length,
    },
  },
  isLoading: false,
  isError: false,
  refetch: vi.fn(),
});

describe("Connected Accounts > Refresh Models", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders for an admin and reports a Codex-only static list as not synced", async () => {
    mockPoolsQuery.mockReturnValue(poolsData([workspaceCodex]));
    mockMutateAsync.mockResolvedValueOnce({
      live_synced: 0,
      live_failed: 0,
      static_fallback_count: 6,
      live_model_count: 0,
      connected_provider_count: 1,
    });

    renderPanel({ user: { id: "admin-1" }, canEdit: true });
    fireEvent.click(
      screen.getByTestId("connected-accounts-refresh-models-btn"),
    );

    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, opts] = mockEnqueueSnackbar.mock.calls[0];
    expect(message).toBe(
      "Using default list, not synced (6 models across 1 provider)",
    );
    expect(opts.variant).toBe("info");
  });

  it("is absent for a member who manages no account", () => {
    mockPoolsQuery.mockReturnValue(poolsData([workspaceCodex]));
    renderPanel({ user: { id: "member-1" }, canEdit: false });
    expect(
      screen.queryByTestId("connected-accounts-refresh-models-btn"),
    ).toBeNull();
  });

  it("renders for a member who owns a personal account", () => {
    mockPoolsQuery.mockReturnValue(
      poolsData([
        workspaceCodex,
        {
          ...workspaceCodex,
          id: "acc-p",
          label: "My Personal Codex",
          scope: "personal",
          owner_user_id: "member-1",
        },
      ]),
    );
    renderPanel({ user: { id: "member-1" }, canEdit: false });
    expect(
      screen.getByTestId("connected-accounts-refresh-models-btn"),
    ).toBeTruthy();
  });

  it("is absent in an empty workspace", () => {
    mockPoolsQuery.mockReturnValue(poolsData([]));
    renderPanel({ user: { id: "admin-1" }, canEdit: true });
    expect(
      screen.queryByTestId("connected-accounts-refresh-models-btn"),
    ).toBeNull();
  });
});

describe("Connected Accounts > Refresh usage", () => {
  const mine = { ...workspaceCodex, id: "acc-me", scope: "personal" };
  const refresh = () =>
    fireEvent.click(screen.getByTestId("connected-accounts-refresh-usage-btn"));
  const toast = async () => {
    await waitFor(() => expect(mockEnqueueSnackbar).toHaveBeenCalledTimes(1));
    const [message, { variant }] = mockEnqueueSnackbar.mock.calls[0];
    return [message, variant];
  };
  beforeEach(() => {
    vi.clearAllMocks();
    mockPoolsQuery.mockReturnValue(poolsData([workspaceCodex, mine]));
  });

  it("asks for the limits of the accounts the person manages and says so", async () => {
    mockRefreshUsage.mockResolvedValue({ id: "acc-me" });
    renderPanel({ user: { id: "admin-1" }, canEdit: false });
    refresh();
    expect(await toast()).toEqual([
      "Limits refreshed for 1 account",
      "success",
    ]);
    expect(mockRefreshUsage.mock.calls).toEqual([["acc-me"]]);
  });

  it("does not claim success on a gateway without the route", async () => {
    mockRefreshUsage.mockResolvedValue({ supported: false });
    renderPanel({ user: { id: "admin-1" }, canEdit: true });
    refresh();
    expect((await toast())[1]).toBe("info");
  });

  it("counts the accounts that failed", async () => {
    mockRefreshUsage
      .mockResolvedValueOnce({})
      .mockRejectedValueOnce(new Error("down"));
    renderPanel({ user: { id: "admin-1" }, canEdit: true });
    refresh();
    expect(await toast()).toEqual([
      "Limits of 1 of 2 accounts could not be refreshed",
      "warning",
    ]);
  });

  it("labels the row's button Refresh", () => {
    renderPanel({ user: { id: "admin-1" }, canEdit: true });
    expect(
      screen.getByTestId("pool-refresh-oauth-btn-acc-me"),
    ).toHaveTextContent(/^Refresh$/);
  });
});

describe("Connected Accounts > Test", () => {
  it("offers models that a refresh finds while the dialog is open", async () => {
    vi.clearAllMocks();
    const wildcard = { ...workspaceCodex, models: ["*"] };
    mockPoolsQuery.mockReturnValue(poolsData([wildcard]));
    const view = renderPanel({ user: { id: "admin-1" }, canEdit: true });
    fireEvent.click(screen.getByTestId("pool-test-btn-acc-ws"));
    expect(
      await screen.findByTestId("connected-test-no-models"),
    ).toBeInTheDocument();

    mockPoolsQuery.mockReturnValue(
      poolsData([{ ...wildcard, discovered_models: ["gpt-5-codex"] }]),
    );
    view.rerender(panel({ user: { id: "admin-1" }, canEdit: true }));
    await waitFor(() =>
      expect(screen.getByTestId("connected-test-model-select")).toHaveValue(
        "pool:openai-codex/gpt-5-codex",
      ),
    );
  });
});
