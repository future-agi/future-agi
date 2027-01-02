import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import ThinkingLevelPill from "../ThinkingLevelPill";
import { REASONING_EFFORT_SET } from "../index";
import {
  resolveModelReasoningCapabilities,
  sanitizeReasoningEffort,
} from "../reasoningCapabilities";

describe("resolveModelReasoningCapabilities (#18566 contract)", () => {
  it("prefers server-emitted supports_reasoning and reasoning_levels", () => {
    const caps = resolveModelReasoningCapabilities({
      model_name: "custom-thinker",
      supports_reasoning: true,
      reasoning_levels: ["low", "medium", "high", "max"],
    });
    expect(caps).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "max"],
    });

    expect(
      resolveModelReasoningCapabilities({
        model_name: "gpt-5.4",
        supports_reasoning: false,
        reasoning_levels: [],
      }),
    ).toEqual({ supportsReasoning: false, levels: [] });
  });

  it("matches provider-exact levels for Claude, Gemini, OpenAI, and rejects Turing/Jev", () => {
    expect(resolveModelReasoningCapabilities("claude-opus-4-6").levels).toEqual(
      ["low", "medium", "high", "max"],
    );
    expect(resolveModelReasoningCapabilities("claude-opus-4-7").levels).toEqual(
      ["low", "medium", "high", "xhigh", "max"],
    );
    expect(resolveModelReasoningCapabilities("gemini-2.5-flash").levels).toEqual(
      ["none", "minimal", "low", "medium", "high"],
    );
    expect(resolveModelReasoningCapabilities("gpt-5.4").levels).toEqual([
      "none",
      "low",
      "medium",
      "high",
      "xhigh",
    ]);
    expect(resolveModelReasoningCapabilities("o3-mini").levels).toEqual([
      "low",
      "medium",
      "high",
    ]);
    expect(resolveModelReasoningCapabilities("turing_large")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("jev-1.14.0")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("gpt-4o")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
  });

  it("recognizes gateway supported_parameters including reasoning_effort", () => {
    const caps = resolveModelReasoningCapabilities("vendor/new-model-x", {
      supportedParameters: ["temperature", "reasoning_effort"],
    });
    expect(caps.supportsReasoning).toBe(true);
    expect(caps.levels).toEqual(["low", "medium", "high"]);
  });

  it("sanitizes unsupported levels back to null (Auto)", () => {
    expect(sanitizeReasoningEffort("xhigh", ["low", "medium", "high"])).toBeNull();
    expect(sanitizeReasoningEffort("auto", ["low", "medium", "high"])).toBeNull();
    expect(sanitizeReasoningEffort("high", ["low", "medium", "high"])).toBe("high");
  });
});

describe("ThinkingLevelPill", () => {
  it("hides cleanly when model does not support reasoning", () => {
    render(
      <ThinkingLevelPill
        value={null}
        onChange={vi.fn()}
        levels={[]}
        supportsReasoning={false}
      />,
    );
    expect(screen.queryByTestId("thinking-level-pill")).not.toBeInTheDocument();
  });

  it("renders only the model's valid levels and supports Auto (null) reset semantics", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <ThinkingLevelPill
        value="high"
        onChange={onChange}
        levels={["low", "medium", "high", "max"]}
        supportsReasoning
      />,
    );

    const trigger = screen.getByTestId("thinking-level-pill");
    expect(trigger).toHaveTextContent("Thinking: High");
    await user.click(trigger);

    expect(screen.getByTestId("thinking-level-option-auto")).toBeInTheDocument();
    expect(screen.getByTestId("thinking-level-option-max")).toBeInTheDocument();
    expect(screen.queryByTestId("thinking-level-option-xhigh")).not.toBeInTheDocument();

    await user.click(screen.getByTestId("thinking-level-option-auto"));
    expect(onChange).toHaveBeenCalledWith(null);
  });
});

describe("resolveModelReasoningCapabilities — #18566 exact backend parity (P1-5)", () => {
  it("matches every OpenAI, Claude, Gemini, xAI, Mistral, Groq/Qwen3, and unsupported entry in #18566", () => {
    // OpenAI GPT-6 / GPT-5 / o-series
    expect(resolveModelReasoningCapabilities("gpt-6.3-astra")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-6-astra")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-6-sol")).toEqual({
      supportsReasoning: true,
      levels: ["none", "low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-6-sol-pro")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-6.1-terra")).toEqual({
      supportsReasoning: true,
      levels: ["none", "low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-5.4")).toEqual({
      supportsReasoning: true,
      levels: ["none", "low", "medium", "high", "xhigh"],
    });
    expect(resolveModelReasoningCapabilities("gpt-5.6")).toEqual({
      supportsReasoning: true,
      levels: ["none", "low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-5.6-pro")).toEqual({
      supportsReasoning: true,
      levels: ["medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("gpt-5-pro")).toEqual({
      supportsReasoning: true,
      levels: ["high"],
    });
    expect(resolveModelReasoningCapabilities("gpt-5")).toEqual({
      supportsReasoning: true,
      levels: ["minimal", "low", "medium", "high"],
    });
    expect(resolveModelReasoningCapabilities("gpt-5-chat")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("o1-mini")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("o1-preview")).toEqual({
      supportsReasoning: false,
      levels: [],
    });

    // Claude
    expect(resolveModelReasoningCapabilities("claude-sonnet-4-5")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("claude-haiku-4-5")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("claude-3-7-sonnet")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("claude-opus-4-5")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high"],
    });
    expect(resolveModelReasoningCapabilities("claude-sonnet-4-6")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "max"],
    });
    expect(resolveModelReasoningCapabilities("claude-fable-5-2")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "xhigh", "max"],
    });
    expect(resolveModelReasoningCapabilities("claude-fable-4-8")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "max"],
    });

    // Gemini / Grok / Mistral / DeepSeek
    expect(resolveModelReasoningCapabilities("gemini-3-pro-preview")).toEqual({
      supportsReasoning: true,
      levels: ["low", "high"],
    });
    expect(resolveModelReasoningCapabilities("gemini-4-neon")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "xhigh"],
    });
    expect(resolveModelReasoningCapabilities("grok-3-mini")).toEqual({
      supportsReasoning: true,
      levels: ["low", "high"],
    });
    expect(resolveModelReasoningCapabilities("grok-4.7")).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high", "xhigh"],
    });
    expect(resolveModelReasoningCapabilities("deepseek-r1")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("qwen3-coder")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
    expect(resolveModelReasoningCapabilities("magistral-medium")).toEqual({
      supportsReasoning: true,
      levels: ["none", "low", "medium", "high"],
    });
    expect(resolveModelReasoningCapabilities("mistral-large-3")).toEqual({
      supportsReasoning: false,
      levels: [],
    });
  });

  it("never lets gateway supported_parameters=[reasoning] override known #18566 non-effort families while keeping uncatalogued models supported (#211 P1)", () => {
    for (const id of [
      "anthropic/claude-sonnet-4.5",
      "anthropic/claude-haiku-4.5",
      "anthropic/claude-3-7-sonnet",
      "deepseek/deepseek-r1",
      "spacexai/grok-4.20-reasoning",
      "google/gemini-2.0-flash",
    ]) {
      expect(
        resolveModelReasoningCapabilities({
          id,
          supported_parameters: ["reasoning", "include_reasoning"],
        }),
      ).toEqual({ supportsReasoning: false, levels: [] });
    }

    expect(
      resolveModelReasoningCapabilities({
        id: "moonshotai/kimi-k2-thinking",
        supported_parameters: ["reasoning", "include_reasoning"],
      }),
    ).toEqual({
      supportsReasoning: true,
      levels: ["low", "medium", "high"],
    });
  });
});

describe("ThinkingLevelPill — stale unsupported value reset (P2-4)", () => {
  it("emits onChange(null) when selecting Auto to clear a stale unsupported saved value", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <ThinkingLevelPill
        value="minimal"
        onChange={onChange}
        levels={["low", "medium", "high"]}
        supportsReasoning
      />,
    );
    await user.click(screen.getByTestId("thinking-level-pill"));
    await user.click(screen.getByTestId("thinking-level-option-auto"));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it("exports REASONING_EFFORT_SET from model-picker barrel (P1-1) and renders menu option descriptions (P2-1)", async () => {
    expect(REASONING_EFFORT_SET).toBeInstanceOf(Set);
    expect(REASONING_EFFORT_SET.has("high")).toBe(true);
    expect(REASONING_EFFORT_SET.has("max")).toBe(true);

    const user = userEvent.setup();
    render(
      <ThinkingLevelPill
        value={null}
        onChange={vi.fn()}
        levels={["low", "medium", "high"]}
        supportsReasoning
      />,
    );
    await user.click(screen.getByTestId("thinking-level-pill"));
    expect(
      screen.getByText("Use the model's default reasoning behavior"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Deeper reasoning for harder tasks"),
    ).toBeInTheDocument();
  });

});
