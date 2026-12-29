import { describe, expect, it } from "vitest";

import { validateContractedResponse } from "src/api/contracts/openapi-contract";
import type { TwoFactorStatusApi } from "src/generated/api-contracts/api.schemas";
import { Accounts2faStatusListResponse } from "src/generated/api-contracts/api.zod";

const validate = (data: unknown) =>
  validateContractedResponse({
    status: 200,
    data,
    config: { method: "get", url: "/accounts/2fa/status/" },
  });

const disabled = {
  two_factor_enabled: false,
  methods: {
    totp: { enabled: false, confirmed_at: null },
    passkey: { enabled: false, count: 0 },
  },
  recovery_codes_remaining: null,
} satisfies TwoFactorStatusApi;

describe("GET /accounts/2fa/status/", () => {
  it.each([
    disabled,
    {
      two_factor_enabled: true,
      methods: {
        totp: { enabled: true, confirmed_at: "2026-01-02T03:04:05Z" },
        passkey: { enabled: true, count: 2 },
      },
      recovery_codes_remaining: 10,
    } satisfies TwoFactorStatusApi,
  ])("preserves the response when enabled=$two_factor_enabled", (data) => {
    expect(Accounts2faStatusListResponse.parse(data)).toEqual(data);
    const result = validate(data);
    expect(result).not.toHaveProperty("skipped", true);
    expect(result.ok).toBe(true);
  });

  it.each([
    { totp: "disabled", passkey: "disabled" },
    { totp: { enabled: false } },
    { passkey: { enabled: false, count: "0" } },
    { passkey: null },
  ])("rejects invalid methods %j", (invalid) => {
    const data = {
      ...disabled,
      methods: { ...disabled.methods, ...invalid },
      recovery_codes_remaining: 0,
    };
    expect(Accounts2faStatusListResponse.safeParse(data).success).toBe(false);
    expect(validate(data).ok).toBe(false);
  });
});
