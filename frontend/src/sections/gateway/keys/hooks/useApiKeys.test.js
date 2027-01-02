import { describe, expect, it } from "vitest";
import { normalizeApiKey } from "./useApiKeys";

describe("normalizeApiKey", () => {
  it("preserves a partial-revocation warning for the mutation caller", () => {
    const warning = "Key revoked locally but the gateway could not be reached.";
    expect(normalizeApiKey({ status: "revoked", warning })).toMatchObject({
      status: "revoked",
      warning,
    });
  });

  it("maps canonical snake_case API key fields to UI field names", () => {
    const normalized = normalizeApiKey({
      id: "key-id",
      gateway_key_id: "gateway-key-id",
      key_prefix: "pk-smoke",
      allowed_models: ["gpt-4o-mini"],
      allowed_providers: ["openai"],
      created_at: "2026-05-25T01:02:03Z",
      updated_at: "2026-05-25T02:03:04Z",
      last_used_at: "2026-05-25T03:04:05Z",
      expires_at: "2099-06-25T01:02:03Z",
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
      expiresAt: "2099-06-25T01:02:03Z",
      status: "active",
    });
    expect(normalized.gateway_key_id).toBe("gateway-key-id");
  });

  it("keeps an unknown IP address limit apart from no limit", () => {
    const ips = (key) => normalizeApiKey(key).allowedIps;

    expect(ips({ allowed_ips: ["203.0.113.7"] })).toEqual(["203.0.113.7"]);
    expect(ips({ allowed_ips: [] })).toEqual([]);
    expect(ips({})).toBeNull();
  });

  it("maps the snake_case secret rotation fields the serializers send", () => {
    const normalized = normalizeApiKey({
      id: "key-id",
      status: "active",
      previous_key_prefix: "sk-agentcc-old",
      previous_key_expires_at: "2099-06-25T01:02:03Z",
      previous_secret_active: true,
      secret_rotated_at: "2026-05-25T01:02:03Z",
      previous_secret_last_used_at: "2026-05-25T02:03:04Z",
      previous_secret_request_count: 3,
    });

    expect(normalized).toMatchObject({
      previousKeyPrefix: "sk-agentcc-old",
      previousKeyExpiresAt: "2099-06-25T01:02:03Z",
      previousSecretActive: true,
      secretRotatedAt: "2026-05-25T01:02:03Z",
      previousSecretLastUsedAt: "2026-05-25T02:03:04Z",
      previousSecretRequestCount: 3,
    });
  });

  it("keeps an unknown previous secret request count apart from 0", () => {
    const count = (fields) =>
      normalizeApiKey({ id: "key-id", ...fields }).previousSecretRequestCount;

    expect(count({ previous_secret_request_count: null })).toBeNull();
    expect(count({})).toBeNull();
    expect(count({ previous_secret_request_count: 0 })).toBe(0);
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
});
