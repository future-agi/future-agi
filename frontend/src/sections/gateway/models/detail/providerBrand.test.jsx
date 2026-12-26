import { describe, expect, it } from "vitest";

import { buildModelQuickstartSnippets } from "./providerBrand";

describe("buildModelQuickstartSnippets", () => {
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

  it("emits temperature and max_tokens in cURL, Python, and TypeScript snippets", () => {
    const snippets = buildModelQuickstartSnippets({
      modelId: "openai/gpt-4o-mini",
      baseUrl: "https://gateway.example.test/v1",
      temperature: 0.3,
      maxTokens: 512,
    });

    expect(snippets.curl.code).toContain('"temperature": 0.3');
    expect(snippets.curl.code).toContain('"max_tokens": 512');
    expect(snippets.python.code).toContain("temperature=0.3");
    expect(snippets.python.code).toContain("max_tokens=512");
    expect(snippets.typescript.code).toContain("temperature: 0.3");
    expect(snippets.typescript.code).toContain("max_tokens: 512");
  });

  it.each([undefined, null])(
    "omits temperature %s and empty max_tokens",
    (temperature) => {
      const snippets = buildModelQuickstartSnippets({
        modelId: "openai/gpt-4o-mini",
        baseUrl: "https://gateway.example.test/v1",
        temperature,
        maxTokens: "",
      });

      for (const key of ["curl", "python", "typescript"]) {
        expect(snippets[key].code, key).not.toContain("temperature");
        expect(snippets[key].code, key).not.toContain("max_tokens");
      }
      expect(snippets.cli.code).not.toContain("--max-output-tokens");
    },
  );

  it("uses valid Omega CLI flags and single-quotes shell metacharacters in prompts", () => {
    const prompt = "Check `date` and $(whoami) in user's query";
    const snippets = buildModelQuickstartSnippets({
      modelId: "openai/gpt-4o-mini",
      baseUrl: "https://gateway.example.test/v1",
      prompt,
      temperature: 0.4,
      maxTokens: 256,
    });

    const cli = snippets.cli.code;
    expect(cli).toContain("omega chat --model 'openai/gpt-4o-mini'");
    expect(cli).toContain("--max-output-tokens 256");
    expect(cli).not.toContain("--temperature");
    expect(cli).not.toContain("--max-tokens");
    expect(cli).toContain("'Check `date` and $(whoami) in user'\\''s query'");
    expect(cli).not.toContain('"Check `date`');
  });
});
