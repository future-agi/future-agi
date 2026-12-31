import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import useConnectedAccountModels, {
  bareModelId,
  connectedModelKey,
  connectedPlaygroundUrl,
  groupConnectedModels,
  modelsForAccount,
  normalizeConnectedAccounts,
  normalizeConnectedModels,
  parseConnectedModelKey,
  testConnectedModel,
} from "../useConnectedAccountModels";
import { useAccountPoolModels } from "../useAccountPools";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({ default: api }));

const POOLS = {
  accounts: [
    {
      id: "a1",
      provider: "openai",
      label: "Prod OpenAI",
      scope: "workspace_pool",
      status: "active",
      auth_type: "api_key",
      key_fingerprint: "sk-...9f2a",
      models: ["gpt-5", "gpt-5-mini"],
    },
    {
      id: "a2",
      provider: "anthropic",
      label: "Paused Claude",
      paused: true,
      models: ["claude-sonnet-4-5"],
    },
  ],
  policy: { strategy: "least_utilized" },
};
// The gateway's answer, which Django passes on (agentcc-gateway
// internal/accountpool: ListModels in handlers.go, PoolModelSummary).
const POOL_MODELS = [
  {
    id: "gpt-5",
    provider: "openai",
    account_count: 2,
    active_accounts: 2,
    cooling_accounts: 0,
    headroom_pct: 70,
    scopes: ["workspace_pool"],
    auth_types: ["oauth"],
  },
  {
    id: "xai/grok-4",
    provider: "xai",
    account_count: 1,
    active_accounts: 1,
    cooling_accounts: 0,
    headroom_pct: 100,
    scopes: ["personal"],
    auth_types: ["oauth2"],
  },
];
const MODELS = { object: "list", models: POOL_MODELS, data: POOL_MODELS };

function wrapper({ children }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe("connected-model keys", () => {
  it("builds and parses pool:<provider>/<model> keys, stripping a same-provider prefix", () => {
    expect(connectedModelKey("OpenAI", "openai/gpt-5")).toBe(
      "pool:openai/gpt-5",
    );
    expect(connectedModelKey("openrouter", "meta/llama-4")).toBe(
      "pool:openrouter/meta/llama-4",
    );
    expect(parseConnectedModelKey("pool:openrouter/meta/llama-4")).toEqual({
      provider: "openrouter",
      modelId: "meta/llama-4",
    });
    expect(parseConnectedModelKey("gpt-5")).toBeNull();
    expect(parseConnectedModelKey("pool:openai/")).toBeNull();
    expect(bareModelId("xai", "xai/grok-4")).toBe("grok-4");
  });

  it("links to the gateway playground with the model and prompt", () => {
    const url = connectedPlaygroundUrl(
      { provider: "openai", modelId: "gpt-5" },
      { prompt: "hi" },
    );
    expect(url).toContain("/dashboard/gateway/playground?");
    expect(new URLSearchParams(url.split("?")[1]).get("connectedModel")).toBe(
      "pool:openai/gpt-5",
    );
  });
});

describe("normalizers never throw on foreign payloads", () => {
  it.each([
    undefined,
    null,
    "<!doctype html><html></html>",
    { status: true, result: { gateway_synced: true } },
    { accounts: "x" },
  ])("returns empty lists for %p", (payload) => {
    expect(normalizeConnectedAccounts(payload)).toEqual([]);
    expect(normalizeConnectedModels(payload)).toEqual([]);
  });

  it("merges the pooled models list with account-declared models and skips paused accounts", () => {
    const accounts = normalizeConnectedAccounts(POOLS);
    const models = normalizeConnectedModels(
      MODELS,
      accounts.filter((a) => !a.paused),
      "least_utilized",
    );
    expect(models.map((m) => m.id)).toEqual([
      "pool:openai/gpt-5",
      "pool:openai/gpt-5-mini",
      "pool:xai/grok-4",
    ]);
    const gpt5 = models[0];
    expect(gpt5).toMatchObject({
      modelId: "gpt-5",
      provider: "openai",
      providerLabel: "OpenAI",
      displayName: "gpt-5",
      accountCount: 2,
      strategy: "least_utilized",
      isConnectedAccount: true,
    });
    expect(groupConnectedModels(models).map((g) => g.provider)).toEqual([
      "openai",
      "xai",
    ]);
    expect(modelsForAccount(accounts[1]).map((m) => m.modelId)).toEqual([
      "claude-sonnet-4-5",
    ]);
  });
});

describe("useConnectedAccountModels", () => {
  beforeEach(() => vi.clearAllMocks());

  it("loads connected accounts and their pooled models silently", async () => {
    api.get.mockImplementation((url) =>
      Promise.resolve({ data: url.endsWith("/models") ? MODELS : POOLS }),
    );
    const { result } = renderHook(() => useConnectedAccountModels(), {
      wrapper,
    });
    // Two models the accounts declare, and one only the pooled list has.
    await waitFor(() =>
      expect(result.current.connectedModels.map((m) => m.id)).toEqual([
        "pool:openai/gpt-5",
        "pool:openai/gpt-5-mini",
        "pool:xai/grok-4",
      ]),
    );
    expect(result.current.hasConnectedAccounts).toBe(true);
    expect(result.current.strategy).toBe("least_utilized");
    expect(result.current.groupedByProvider[0].providerLabel).toBe("OpenAI");
    expect(typeof result.current.testConnectedModel).toBe("function");
    expect(api.get.mock.calls.map(([url]) => url).sort()).toEqual([
      "/agentcc/account-pools",
      "/agentcc/account-pools/models",
    ]);
    for (const [, config] of api.get.mock.calls)
      expect(config._retry).toBe(true);
  });

  it("reads the pooled models list only while enabled", async () => {
    api.get.mockResolvedValue({ data: MODELS });
    renderHook(() => useAccountPoolModels({ enabled: false }), { wrapper });
    expect(api.get).not.toHaveBeenCalled();
    const { result } = renderHook(() => useAccountPoolModels(), { wrapper });
    await waitFor(() => expect(result.current.data).toEqual(MODELS));
    expect(api.get.mock.calls.map(([url]) => url)).toEqual([
      "/agentcc/account-pools/models",
    ]);
  });

  it("queries /agentcc/account-pools/models when useAccountPoolModels is enabled", async () => {
    api.get.mockResolvedValue({ data: MODELS });
    renderHook(() => useAccountPoolModels({ enabled: true }), { wrapper });
    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(
        "/agentcc/account-pools/models",
        expect.any(Object),
      ),
    );
  });

  it("is empty, not an error, when the gateway refuses or is missing", async () => {
    api.get.mockRejectedValue({
      statusCode: 401,
      error: { code: "unauthorized" },
    });
    const { result } = renderHook(() => useConnectedAccountModels(), {
      wrapper,
    });
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(result.current.connectedModels).toEqual([]);
    expect(result.current.hasConnectedAccounts).toBe(false);
  });

  it("does not fetch while disabled", () => {
    renderHook(() => useConnectedAccountModels({ enabled: false }), {
      wrapper,
    });
    expect(api.get).not.toHaveBeenCalled();
  });

  it("works outside a QueryClientProvider without fetching or throwing", () => {
    const { result } = renderHook(() => useConnectedAccountModels());
    expect(result.current.connectedModels).toEqual([]);
    expect(api.get).not.toHaveBeenCalled();
  });
});

describe("testConnectedModel", () => {
  beforeEach(() => vi.clearAllMocks());

  it("posts one real run to the pool test endpoint and returns routing evidence", async () => {
    api.post.mockResolvedValue({
      data: {
        status: "ok",
        reply: "I am gpt-5.",
        model: "gpt-5",
        latency_ms: 412,
        cache_read_tokens: 32,
        sticky_account_hit: true,
        strategy: "cache_sticky_balanced",
        routed_account: {
          id: "a1",
          label: "Prod OpenAI",
          key_fingerprint: "sk-...9f2a",
        },
        usage: {
          prompt_tokens: 40,
          completion_tokens: 3,
          total_tokens: 43,
          cache_read_tokens: 32,
        },
      },
    });
    const out = await testConnectedModel({
      provider: "openai",
      modelId: "gpt-5",
      prompt: " hi ",
      accountId: "a1",
    });
    const [url, body, config] = api.post.mock.calls[0];
    expect(url).toBe("/agentcc/account-pools/test");
    expect(body).toEqual({
      model: "gpt-5",
      provider: "openai",
      prompt: "hi",
      account_id: "a1",
    });
    expect(config._retry).toBe(true);
    expect(out).toMatchObject({
      status: "ok",
      reply: "I am gpt-5.",
      latencyMs: 412,
      cacheReadTokens: 32,
      stickyHit: true,
      routedAccount: { id: "a1" },
      usage: { totalTokens: 43 },
    });
  });

  it("treats a 200 that is not a test result (stub or SPA page) as unavailable", async () => {
    api.post.mockResolvedValue({
      data: { status: true, result: { gateway_synced: true } },
    });
    expect(
      (
        await testConnectedModel({
          provider: "openai",
          modelId: "gpt-5",
          prompt: "hi",
        })
      ).status,
    ).toBe("unavailable");
    api.post.mockResolvedValue({ data: "<!doctype html>" });
    expect(
      (
        await testConnectedModel({
          provider: "openai",
          modelId: "gpt-5",
          prompt: "hi",
        })
      ).status,
    ).toBe("unavailable");
  });

  it.each([
    [{ statusCode: 404 }, "unavailable"],
    [
      {
        statusCode: 409,
        error: {
          code: "no_eligible_account",
          message: "No connected account can serve this model right now.",
        },
      },
      "no_account",
    ],
    [{ statusCode: 401 }, "unauthorized"],
    [
      {
        statusCode: 502,
        error: {
          message:
            "The provider rejected this connected account's credentials.",
        },
        routed_account: { id: "a1" },
      },
      "error",
    ],
  ])("maps %p to %s without throwing", async (err, status) => {
    api.post.mockRejectedValue(err);
    const out = await testConnectedModel({
      provider: "openai",
      modelId: "gpt-5",
      prompt: "hi",
    });
    expect(out.status).toBe(status);
    expect(out.error).toBeTruthy();
  });

  it("refuses to send without a model or prompt", async () => {
    expect(
      (await testConnectedModel({ modelId: "gpt-5", prompt: "  " })).status,
    ).toBe("error");
    expect(api.post).not.toHaveBeenCalled();
  });
});

describe("order, quota and refused runs", () => {
  it("keeps the server's model order inside a provider", () => {
    const ids = ["gpt-5.4", "gpt-5.3-codex", "gpt-5.1-codex-mini"];
    const models = normalizeConnectedModels({
      models: [
        { provider: "xai", id: "grok-4" },
        ...ids.map((id) => ({
          provider: "openai",
          id,
          models_verified: false,
        })),
      ],
    });
    expect(models.map((m) => m.modelId)).toEqual([...ids, "grok-4"]);
    expect(models[0].modelsVerified).toBe(false);
    expect(models[3].modelsVerified).toBeNull();
  });

  it("takes a model's quota from the account with the most headroom, else the first to recover", () => {
    const account = (id, status, quota) => ({
      id,
      provider: "openai",
      status,
      models: ["gpt-5"],
      quota,
    });
    const quotaOf = (...accounts) =>
      normalizeConnectedModels(
        null,
        normalizeConnectedAccounts({ accounts }),
      )[0].quota;
    const low = account("a", "active", { headroom_pct: 10 });
    const high = account("b", "active", { headroom_pct: 60 });
    const late = account("c", "cooling", {
      cooldown_until: "2030-01-02T00:00:00Z",
    });
    const soon = account("d", "cooling", {
      cooldown_until: "2030-01-01T00:00:00Z",
    });
    expect(quotaOf(low, late, high)).toBe(high.quota);
    expect(quotaOf(late, soon)).toBe(soon.quota);
  });

  it("says why a run was refused and when the limit resets", async () => {
    api.post.mockRejectedValueOnce({
      statusCode: 429,
      provider_error_type: "usage_limit_reached",
      retry_after_seconds: 90,
      quota: { windows: [{ name: "5h", reset_at: "2030-01-01T00:00:00Z" }] },
      error: { code: "upstream_error", message: "Limit reached" },
    });
    const result = await testConnectedModel({ modelId: "gpt-5", prompt: "hi" });
    expect(result).toMatchObject({
      status: "error",
      errorType: "usage_limit_reached",
      retryAfterSec: 90,
      resetsAt: "2030-01-01T00:00:00Z",
    });
  });
});

describe("modelsForAccount", () => {
  const ids = (extra) =>
    modelsForAccount({ id: "a", provider: "openai", ...extra }).map(
      (m) => m.modelId,
    );

  it.each([[["*"]], [[]], [undefined]])(
    "offers what was discovered when the account lists %j",
    (models) => {
      expect(
        ids({ models, discovered_models: ["gpt-5", "gpt-5-mini"] }),
      ).toEqual(["gpt-5", "gpt-5-mini"]);
    },
  );

  it("keeps to the account's own list when it has one", () => {
    expect(ids({ models: ["gpt-5"], discovered_models: ["o9"] })).toEqual([
      "gpt-5",
    ]);
  });
});
