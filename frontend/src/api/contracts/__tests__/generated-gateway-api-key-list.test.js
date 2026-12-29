import { describe, expect, it } from "vitest";

import { AgentccApiKeysListResponse } from "src/generated/api-contracts/api.zod";
import payloads from "../../../../../futureagi/agentcc/tests/api_key_list_payloads.json";

describe("GET /agentcc/api-keys/", () => {
  it.each([
    ["empty", { status: true, result: [] }],
    ["organization", payloads.organization],
    ["workspace", payloads.workspace],
  ])("preserves the complete %s response", (_, body) => {
    expect(AgentccApiKeysListResponse.parse(body)).toEqual(body);
  });

  const key = payloads.organization.result[0];

  it("requires every field even when its value can be null", () => {
    for (const field of Object.keys(key)) {
      const incomplete = { ...key };
      delete incomplete[field];
      expect(
        AgentccApiKeysListResponse.safeParse({
          status: true,
          result: [incomplete],
        }).success,
        field,
      ).toBe(false);
    }
  });

  it.each([
    { project: "invalid" },
    { user: 42 },
    { workspace: "" },
    { last_used_at: "yesterday" },
    { expires_at: false },
    { key_prefix: null },
    { allowed_models: {} },
    { allowed_models: [1] },
    { allowed_providers: [null] },
    { previous_key_prefix: null },
    { previous_key_expires_at: "soon" },
    { previous_secret_active: "yes" },
    { secret_rotated_at: 0 },
  ])("rejects invalid key fields %j", (fields) => {
    expect(
      AgentccApiKeysListResponse.safeParse({
        status: true,
        result: [{ ...key, ...fields }],
      }).success,
    ).toBe(false);
  });

  it("rejects a paginated page", () => {
    expect(
      AgentccApiKeysListResponse.safeParse({ count: 0, results: [] }).success,
    ).toBe(false);
  });
});
