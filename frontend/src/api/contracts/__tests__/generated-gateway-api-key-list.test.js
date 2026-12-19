import { describe, expect, it } from "vitest";

import { AgentccApiKeysListResponse } from "src/generated/api-contracts/api.zod";

describe("GET /agentcc/api-keys/", () => {
  it.each([{ result: [] }, { result: [{ name: "gateway-key" }] }])(
    "accepts the success envelope with $result",
    ({ result }) => {
      const body = { status: true, result };
      expect(AgentccApiKeysListResponse.parse(body)).toEqual(body);
    },
  );

  it("rejects a paginated page and invalid key items", () => {
    expect(
      AgentccApiKeysListResponse.safeParse({ count: 0, results: [] }).success,
    ).toBe(false);
    expect(
      AgentccApiKeysListResponse.safeParse({ status: true, result: [{}] })
        .success,
    ).toBe(false);
  });
});
