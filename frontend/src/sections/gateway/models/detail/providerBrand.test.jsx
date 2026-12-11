import { describe, expect, it } from "vitest";

import { buildModelQuickstartSnippets } from "./providerBrand";

describe("OME-1800: buildModelQuickstartSnippets", () => {
  it("uses the install's real gateway URL and includes an sk-agentcc- key hint", () => {
    const baseUrl = "http://localhost:8090/v1";
    const snippets = buildModelQuickstartSnippets({
      modelId: "openrouter/openai/gpt-4o-mini",
      baseUrl,
    });

    for (const key of ["python", "typescript", "curl"]) {
      const code = snippets[key].code;
      expect(code, key).toContain(baseUrl);
      expect(code, key).not.toContain("YOUR_GATEWAY_URL");
      expect(code, key).toContain("AGENTCC_API_KEY");
      expect(code, key).toContain("sk-agentcc-");
    }
  });
});
