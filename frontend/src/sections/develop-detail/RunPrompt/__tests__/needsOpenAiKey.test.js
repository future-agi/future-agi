import { describe, expect, it } from "vitest";
import { needsOpenAiKey } from "../common";

const noKeys = [
  { provider: "openai", hasKey: false },
  { provider: "anthropic", hasKey: true },
];
const withOpenAiKey = [{ provider: "openai", hasKey: true }];

const configFor = (model, providers) => ({
  model,
  run_prompt_config:
    providers === undefined ? {} : { model_name: model, providers },
});

describe("needsOpenAiKey", () => {
  it.each(["custom", "azure", "bedrock"])(
    "does not ask for an OpenAI key for a gpt-4o-mini model under the %s provider",
    (provider) => {
      expect(needsOpenAiKey(configFor("gpt-4o-mini", provider), noKeys)).toBe(
        false,
      );
    },
  );

  it("asks for an OpenAI key for the built-in gpt-4o-mini when none is set", () => {
    expect(needsOpenAiKey(configFor("gpt-4o-mini", "openai"), noKeys)).toBe(
      true,
    );
  });

  it("asks for an OpenAI key when the saved column has no provider", () => {
    expect(needsOpenAiKey(configFor("gpt-4o-mini"), noKeys)).toBe(true);
    expect(needsOpenAiKey({ model: "gpt-4o-mini" }, noKeys)).toBe(true);
  });

  it("lets the built-in gpt-4o-mini run once an OpenAI key is set", () => {
    expect(
      needsOpenAiKey(configFor("gpt-4o-mini", "openai"), withOpenAiKey),
    ).toBe(false);
    expect(needsOpenAiKey(configFor("gpt-4o-mini"), withOpenAiKey)).toBe(
      false,
    );
  });

  it("does not check other models", () => {
    expect(needsOpenAiKey(configFor("gpt-4o", "openai"), noKeys)).toBe(false);
  });
});
