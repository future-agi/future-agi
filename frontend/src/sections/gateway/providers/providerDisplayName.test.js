import { describe, expect, it } from "vitest";
import { providerDisplayName } from "./providerDisplayName";

describe("providerDisplayName", () => {
  it("shows a display name the user gave", () => {
    expect(
      providerDisplayName({ name: "openai", display_name: "  Team key  " }),
    ).toBe("Team key");
  });

  it("shows the brand name when the display name is only the ID", () => {
    expect(
      providerDisplayName({ name: "openai", display_name: "openai" }, 0),
    ).toBe("OpenAI");
    expect(providerDisplayName({ name: "openrouter", display_name: "" })).toBe(
      "OpenRouter",
    );
  });

  it.each([
    ["cerebras", "Cerebras"],
    ["deepinfra", "DeepInfra"],
    ["huggingface", "Hugging Face"],
    ["anyscale", "Anyscale"],
    ["replicate", "Replicate"],
    ["xai", "xAI"],
    ["openrouter", "OpenRouter"],
    ["telnyx", "Telnyx"],
    ["greenpt", "GreenPT"],
    ["morse", "Morse"],
  ])("names the %s preset", (id, label) => {
    expect(providerDisplayName({ name: id })).toBe(label);
  });

  it("reads the ID from provider_name or id when name is missing", () => {
    expect(providerDisplayName({ provider_name: "groq" })).toBe("Groq");
    expect(providerDisplayName({ id: "api-route" })).toBe("API Route");
  });

  it.each(["my-proxy", "constructor", "toString"])(
    "keeps the custom ID %s as saved",
    (id) => {
      expect(providerDisplayName({ name: id, display_name: id }, 2)).toBe(id);
    },
  );

  it("numbers a provider only when it has no name at all", () => {
    expect(providerDisplayName({}, 0)).toBe("Provider 1");
    expect(providerDisplayName(null, 2)).toBe("Provider 3");
    expect(providerDisplayName({ display_name: "Team key" }, 0)).toBe(
      "Team key",
    );
  });
});
