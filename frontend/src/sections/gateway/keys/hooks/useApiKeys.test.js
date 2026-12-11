import { afterEach, describe, expect, it, vi } from "vitest";
import { normalizeApiKey } from "./useApiKeys";

describe("normalizeApiKey", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("maps canonical snake_case API key fields to UI field names", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-05-26T00:00:00Z"));
    const normalized = normalizeApiKey({
      id: "key-id",
      gateway_key_id: "gateway-key-id",
      key_prefix: "pk-smoke",
      allowed_models: ["gpt-4o-mini"],
      allowed_providers: ["openai"],
      created_at: "2026-05-25T01:02:03Z",
      updated_at: "2026-05-25T02:03:04Z",
      last_used_at: "2026-05-25T03:04:05Z",
      expires_at: "2026-06-25T01:02:03Z",
      status: "active",
    });

    expect(normalized).toMatchObject({
      id: "key-id",
      gatewayKeyId: "gateway-key-id",
      keyPrefix: "pk-smoke",
      allowedModels: ["gpt-4o-mini"],
      allowedProviders: ["openai"],
      createdAt: "2026-05-25T01:02:03Z",
      updatedAt: "2026-05-25T02:03:04Z",
      lastUsedAt: "2026-05-25T03:04:05Z",
      expiresAt: "2026-06-25T01:02:03Z",
      status: "active",
    });
    expect(normalized.gateway_key_id).toBe("gateway-key-id");
  });

  it("preserves existing camelCase values when both shapes are present", () => {
    const normalized = normalizeApiKey({
      gatewayKeyId: "ui-gateway-key-id",
      gateway_key_id: "api-gateway-key-id",
      keyPrefix: "ui-prefix",
      key_prefix: "api-prefix",
      allowedModels: ["ui-model"],
      allowed_models: ["api-model"],
      allowedProviders: ["ui-provider"],
      allowed_providers: ["api-provider"],
    });

    expect(normalized).toMatchObject({
      gatewayKeyId: "ui-gateway-key-id",
      keyPrefix: "ui-prefix",
      allowedModels: ["ui-model"],
      allowedProviders: ["ui-provider"],
    });
  });

  it("marks active keys with a past expires_at as expired", () => {
    const pastIso = new Date(Date.now() - 60_000).toISOString();
    const key = normalizeApiKey({
      id: "k1",
      status: "active",
      expires_at: pastIso,
    });
    expect(key.status).toBe("expired");
    expect(key.expiresAt).toBe(pastIso);
  });

  it("keeps active keys with a future or null expires_at active", () => {
    const futureIso = new Date(Date.now() + 3600_000).toISOString();
    expect(
      normalizeApiKey({ id: "k2", status: "active", expires_at: futureIso })
        .status,
    ).toBe("active");
    expect(
      normalizeApiKey({ id: "k3", status: "active", expires_at: null }).status,
    ).toBe("active");
  });

  it("preserves revoked status regardless of expires_at", () => {
    const pastIso = new Date(Date.now() - 60_000).toISOString();
    expect(
      normalizeApiKey({ id: "k4", status: "revoked", expires_at: pastIso })
        .status,
    ).toBe("revoked");
  });
});
