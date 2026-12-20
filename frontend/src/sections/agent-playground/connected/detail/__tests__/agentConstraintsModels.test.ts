import { describe, expect, it } from "vitest";
import {
  COMMON_APPROVED_MODELS,
  detectedProvidersFor,
  extractCatalogModelsByProvider,
  modelKey,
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

  it("prefers org catalog models for detected providers and falls back to static suggestions", () => {
    expect(suggestedModelsForProviders([])).toEqual([
      ...COMMON_APPROVED_MODELS,
    ]);
    const catalog = extractCatalogModelsByProvider({
      result: {
        models: [
          { model: "gpt-5.4-preview", provider: "openai" },
          { model: "claude-sonnet-4-6", provider: "anthropic" },
        ],
      },
    });
    expect(suggestedModelsForProviders(["openai"], catalog)).toEqual([
      "gpt-5.4-preview",
    ]);
    const fallback = suggestedModelsForProviders(["anthropic"]);
    expect(fallback).toContain("claude-sonnet-4-6");
    expect(fallback).not.toContain("gpt-4o");
  });

  it("extracts only available chat models using the providers field from LiteLLMModelListView payloads", () => {
    const catalog = extractCatalogModelsByProvider({
      count: 7,
      next: null,
      previous: null,
      results: [
        {
          model_name: "gpt-4o-transcribe",
          providers: "openai",
          is_available: true,
          type: "audio_transcription",
        },
        {
          model_name: "tts-1",
          providers: "openai",
          is_available: true,
          type: "audio",
        },
        {
          model_name: "gpt-5.4-preview",
          providers: "openai",
          is_available: true,
          type: "chat",
        },
        {
          model_name: "gpt-5-unavailable",
          providers: "openai",
          is_available: false,
          type: "chat",
        },
        {
          model_name: "llama-3.3-70b-versatile",
          providers: "groq",
          is_available: true,
          type: "chat",
        },
        {
          model_name: "gemini-2.5-pro",
          providers: "gemini",
          is_available: true,
          type: "chat",
        },
        {
          model_name: "openai/gpt-4o",
          providers: "openrouter",
          is_available: true,
          type: "chat",
        },
      ],
    });

    expect(catalog.openai).toEqual(["gpt-5.4-preview"]);
    expect(catalog.groq).toEqual(["llama-3.3-70b-versatile"]);
    expect(catalog.google).toEqual(["gemini-2.5-pro"]);
  });

  it("deduplicates provider-prefixed and bare names via modelKey while retaining custom typed models", () => {
    expect(modelKey("openai/gpt-4o-mini")).toBe("gpt-4o-mini");
    const options = modelOptionsFor("openai/gpt-4o-mini", ["gpt-4o-mini"], {
      providers: ["openai"],
      customModels: ["my-fine-tuned-model"],
    });
    expect(options).toContain("openai/gpt-4o-mini");
    expect(options).not.toContain("gpt-4o-mini");
    expect(options).toContain("gpt-4o");
    expect(options).toContain("my-fine-tuned-model");
  });

  it("returns null for known/org-catalog models and warns on unlisted models or undetected providers (prefixed and bare)", () => {
    const catalog = { openai: ["gpt-5.4-preview"] } as const;
    expect(unknownModelWarningFor("gpt-5.4-preview", ["openai"], catalog)).toBeNull();
    expect(unknownModelWarningFor("gpt-4o", ["openai"])).toBeNull();
    expect(unknownModelWarningFor("openai/gpt-4o", ["openai"])).toBeNull();
    expect(unknownModelWarningFor("gpt-4o-2024-08-06", ["openai"])).toBeNull();
    expect(
      unknownModelWarningFor("claude-sonnet-4-20250514", ["anthropic"]),
    ).toBeNull();

    expect(unknownModelWarningFor("gpt-4o-typpo", ["openai"])).toMatch(
      /gpt-4o-typpo.*not in the suggested OpenAI list/i,
    );
    expect(
      unknownModelWarningFor("anthropic/claude-sonnet-4", ["openai"]),
    ).toMatch(/Anthropic.*detected providers/i);
    expect(
      unknownModelWarningFor("claude-sonnet-4", ["openai"]),
    ).toMatch(/Anthropic.*detected providers/i);
  });
});
