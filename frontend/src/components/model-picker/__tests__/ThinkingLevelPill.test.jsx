import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import ThinkingLevelPill from "../ThinkingLevelPill";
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
      "minimal",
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
