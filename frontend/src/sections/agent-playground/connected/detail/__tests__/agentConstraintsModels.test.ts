import { describe, expect, it } from "vitest";
import {
  COMMON_APPROVED_MODELS,
  detectedProvidersFor,
  modelOptionsFor,
  suggestedModelsForProviders,
  unknownModelWarningFor,
} from "../agentConstraints";

describe("approved model provider detection and validation", () => {
  it("detects providers from model, provider, stored agent, and env keys while ignoring non-LLM sources", () => {
    expect(
      detectedProvidersFor({
        provider: "github",
        model: "openai/gpt-4o-mini",
        envNames: ["ANTHROPIC_API_KEY", "CUSTOM_TOKEN"],
        storedModelProvider: "google",
      }),
    ).toEqual(["google", "openai", "anthropic"]);
  });

  it("suggests models for detected providers and falls back to common models when none are detected", () => {
    expect(suggestedModelsForProviders([])).toEqual([
      ...COMMON_APPROVED_MODELS,
    ]);
    const suggested = suggestedModelsForProviders(["anthropic"]);
    expect(suggested).toContain("claude-sonnet-4");
    expect(suggested).not.toContain("gpt-4o");
  });

  it("retains custom typed models in modelOptionsFor even after unticking", () => {
    const options = modelOptionsFor("openai/gpt-4o-mini", [], {
      providers: ["openai"],
      customModels: ["my-fine-tuned-model"],
    });
    expect(options).toContain("openai/gpt-4o-mini");
    expect(options).toContain("gpt-4o");
    expect(options).toContain("my-fine-tuned-model");
  });

  it("returns null for known models (including prefixed and dated variants) and warns on typos or wrong provider", () => {
    expect(unknownModelWarningFor("gpt-4o", ["openai"])).toBeNull();
    expect(unknownModelWarningFor("openai/gpt-4o", ["openai"])).toBeNull();
    expect(unknownModelWarningFor("gpt-4o-2024-08-06", ["openai"])).toBeNull();
    expect(
      unknownModelWarningFor("claude-sonnet-4-20250514", ["anthropic"]),
    ).toBeNull();

    expect(unknownModelWarningFor("gpt-4o-typpo", ["openai"])).toMatch(
      /gpt-4o-typpo.*OpenAI/,
    );
    expect(
      unknownModelWarningFor("anthropic/claude-sonnet-4", ["openai"]),
    ).toMatch(/Anthropic.*detected providers/i);
  });
});
