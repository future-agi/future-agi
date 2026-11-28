import { describe, expect, it } from "vitest";

import {
  SimulateAgentDefinitionsVersionsCreateCreateBody,
  TracerObservabilityProviderVerifyApiKeyBody,
  TracerObservabilityProviderVerifyAssistantIdBody,
} from "src/generated/api-contracts/api.zod";

describe.each([
  ["verify key", TracerObservabilityProviderVerifyApiKeyBody],
  ["verify assistant", TracerObservabilityProviderVerifyAssistantIdBody],
  ["save version", SimulateAgentDefinitionsVersionsCreateCreateBody],
])("%s credential source", (_name, schema) => {
  const id = "11111111-1111-4111-8111-111111111111";

  it("preserves an optional UUID without accepting null or an invalid ID", () => {
    const body = { provider: "retell" };
    expect(schema.safeParse(body).success).toBe(true);
    const parsed = schema.parse({ ...body, source_version_id: id });
    expect(parsed.source_version_id).toBe(id);
    for (const value of [null, "", "not-a-uuid"]) {
      const result = schema.safeParse({ ...body, source_version_id: value });
      expect(result.success).toBe(false);
    }
  });
});
