import { describe, it, expect } from "vitest";
import {
  EMPTY_WORKSPACE_MESSAGE,
  NOTHING_MANAGEABLE_MESSAGE,
  canManagePoolAccount,
  refreshModelsToast,
} from "../refreshModelsToast";

const base = {
  live_synced: 0,
  live_failed: 0,
  static_fallback_count: 0,
  skipped_count: 0,
  live_model_count: 0,
  connected_provider_count: 0,
};

describe("refreshModelsToast", () => {
  it("success: only a live sync reads as refreshed, with the connected-provider count", () => {
    const t = refreshModelsToast({
      ...base,
      live_synced: 2,
      live_model_count: 40,
      connected_provider_count: 2,
    });
    expect(t).toEqual({
      message: "Model list refreshed (40 live models across 2 providers)",
      variant: "success",
    });
    expect(t.message).not.toContain("16");
  });

  it("partial failure is a warning naming the first error", () => {
    const t = refreshModelsToast({
      ...base,
      live_synced: 1,
      live_failed: 1,
      live_model_count: 5,
      connected_provider_count: 2,
      errors: [{ error: "401 from provider" }],
    });
    expect(t.variant).toBe("warning");
    expect(t.message).toBe(
      "Refreshed 5 live models across 2 providers (1 account sync failed: 401 from provider)",
    );
  });

  it("all fetches failing is an error and never success", () => {
    const t = refreshModelsToast({
      ...base,
      live_failed: 3,
      connected_provider_count: 1,
      errors: [{ error: "timeout" }],
    });
    expect(t).toEqual({
      message: "Model sync failed for 3 accounts: timeout",
      variant: "error",
    });
  });

  it("Codex-only static fallback says default list, not synced, as info", () => {
    const t = refreshModelsToast({
      ...base,
      static_fallback_count: 6,
      connected_provider_count: 1,
    });
    expect(t.variant).toBe("info");
    expect(t.message).toBe(
      "Using default list, not synced (6 models across 1 provider)",
    );
  });

  it("a member with nothing manageable is told so, not success", () => {
    const t = refreshModelsToast({
      ...base,
      skipped_count: 2,
      connected_provider_count: 1,
    });
    expect(t).toEqual({
      message: NOTHING_MANAGEABLE_MESSAGE,
      variant: "info",
    });
    expect(
      refreshModelsToast({ ...base }, { hasVisibleAccounts: true }).message,
    ).toBe(NOTHING_MANAGEABLE_MESSAGE);
  });

  it("an empty workspace gets the exact empty-workspace wording", () => {
    expect(EMPTY_WORKSPACE_MESSAGE).toBe(
      "No connected OAuth subscriptions to sync models from",
    );
    expect(refreshModelsToast({ ...base })).toEqual({
      message: EMPTY_WORKSPACE_MESSAGE,
      variant: "info",
    });
    expect(refreshModelsToast(undefined)).toEqual({
      message: EMPTY_WORKSPACE_MESSAGE,
      variant: "info",
    });
  });

  it("falls back to the caller provider count when the response has none", () => {
    const { connected_provider_count: _omit, ...noCount } = base;
    const t = refreshModelsToast(
      { ...noCount, live_synced: 1, live_model_count: 1 },
      { fallbackProviderCount: 3 },
    );
    expect(t.message).toBe(
      "Model list refreshed (1 live model across 3 providers)",
    );
  });
});

describe("canManagePoolAccount mirrors the gateway CanMutate rule", () => {
  const ws = { scope: "workspace_pool", owner_user_id: "u1" };
  const personal = { scope: "personal", owner_user_id: "u1" };

  it("admins manage workspace accounts and their own personal ones", () => {
    expect(canManagePoolAccount(ws, { userId: "u2", isAdmin: true })).toBe(
      true,
    );
    expect(
      canManagePoolAccount(
        { ...ws, scope: "workspace" },
        { userId: "u2", isAdmin: true },
      ),
    ).toBe(true);
    expect(
      canManagePoolAccount(personal, { userId: "u2", isAdmin: true }),
    ).toBe(false);
    expect(
      canManagePoolAccount(personal, { userId: "u1", isAdmin: true }),
    ).toBe(true);
  });

  it("members manage only their own personal accounts", () => {
    expect(canManagePoolAccount(ws, { userId: "u1", isAdmin: false })).toBe(
      false,
    );
    expect(
      canManagePoolAccount(personal, { userId: "u1", isAdmin: false }),
    ).toBe(true);
    expect(
      canManagePoolAccount(personal, { userId: "u2", isAdmin: false }),
    ).toBe(false);
    expect(
      canManagePoolAccount(personal, { userId: undefined, isAdmin: false }),
    ).toBe(false);
  });
});
