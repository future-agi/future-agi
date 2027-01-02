import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, userEvent, within } from "src/utils/test-utils";
import UnifiedModelPicker from "../UnifiedModelPicker";

const SAMPLE_MODELS = [
  {
    model_name: "gpt-5.4",
    providers: "openai",
    is_available: true,
    credential_mode: "byok",
    supports_reasoning: true,
    reasoning_levels: ["none", "minimal", "low", "medium", "high", "xhigh"],
  },
  {
    model_name: "gpt-4o",
    providers: "openai",
    is_available: true,
    supports_reasoning: false,
    reasoning_levels: [],
  },
  {
    model_name: "claude-opus-4-6",
    providers: "anthropic",
    is_available: true,
    credential_mode: "managed",
    payer: "future_agi_credits",
    supports_reasoning: true,
    reasoning_levels: ["low", "medium", "high", "max"],
  },
  {
    model_name: "gemini-2.5-pro",
    providers: "google",
    is_available: false,
    supports_reasoning: true,
    reasoning_levels: ["low", "medium", "high"],
  },
  {
    model_name: "turing_large",
    providers: "turing",
    is_available: true,
  },
  {
    model_name: "turing_large_xl",
    providers: "turing",
    is_available: true,
  },
];

describe("UnifiedModelPicker (Option A: Inline Provider Chips)", () => {
  it("strips turing_large_xl always and strips Turing models in chat mode", async () => {
    const user = userEvent.setup();
    render(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value="gpt-5.4"
        onChange={vi.fn()}
        mode="chat"
      />,
    );

    await user.click(screen.getByTestId("unified-model-picker-trigger"));
    const list = screen.getByTestId("unified-model-picker-list");
    expect(within(list).getByText("gpt-5.4")).toBeInTheDocument();
    expect(within(list).queryByText("turing_large")).not.toBeInTheDocument();
    expect(within(list).queryByText("turing_large_xl")).not.toBeInTheDocument();
  });

  it("filters models with Inline Provider Chips and shows Future AGI credits badge on managed models", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value="gpt-5.4"
        onChange={onChange}
      />,
    );

    await user.click(screen.getByTestId("unified-model-picker-trigger"));
    const chipsBar = screen.getByTestId("provider-chips-bar");
    expect(within(chipsBar).getByTestId("provider-chip-all")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(within(chipsBar).getByTestId("provider-chip-anthropic")).toBeInTheDocument();

    // Managed model shows Future AGI credits badge
    const claudeRow = screen.getByTestId("model-picker-row-claude-opus-4-6");
    expect(within(claudeRow).getByText("Future AGI credits")).toBeInTheDocument();

    // Filter to Anthropic chip
    await user.click(within(chipsBar).getByTestId("provider-chip-anthropic"));
    const list = screen.getByTestId("unified-model-picker-list");
    expect(within(list).queryByText("gpt-5.4")).not.toBeInTheDocument();
    expect(within(list).getByText("claude-opus-4-6")).toBeInTheDocument();

    await user.click(screen.getByTestId("model-picker-row-claude-opus-4-6"));
    expect(onChange).toHaveBeenCalledWith(
      "claude-opus-4-6",
      expect.objectContaining({ model_name: "claude-opus-4-6" }),
    );
  });

  it("groups unavailable models under one provider key header instead of repeating per-row errors", async () => {
    const user = userEvent.setup();
    const onAddKey = vi.fn();
    render(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value="gpt-5.4"
        onChange={vi.fn()}
        onAddKey={onAddKey}
      />,
    );

    await user.click(screen.getByTestId("unified-model-picker-trigger"));
    expect(screen.getByText("Ready to run")).toBeInTheDocument();
    expect(screen.getByText("Needs Google key")).toBeInTheDocument();

    await user.click(screen.getByTestId("model-picker-row-gemini-2.5-pro"));
    expect(onAddKey).toHaveBeenCalledWith(
      expect.objectContaining({ model_name: "gemini-2.5-pro" }),
    );
  });

  it("renders inline ThinkingLevelPill only when selected model supports reasoning", async () => {
    const user = userEvent.setup();
    const onThinkingLevelChange = vi.fn();
    const { rerender } = render(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value="claude-opus-4-6"
        onChange={vi.fn()}
        showThinkingLevel
        thinkingLevel="medium"
        onThinkingLevelChange={onThinkingLevelChange}
      />,
    );

    const pill = screen.getByTestId("thinking-level-pill");
    expect(pill).toHaveTextContent("Thinking: Medium");
    await user.click(pill);
    await user.click(screen.getByTestId("thinking-level-option-max"));
    expect(onThinkingLevelChange).toHaveBeenCalledWith("max");

    // Non-reasoning model hides the pill cleanly
    rerender(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value="gpt-4o"
        onChange={vi.fn()}
        showThinkingLevel
        thinkingLevel={null}
        onThinkingLevelChange={onThinkingLevelChange}
      />,
    );
    expect(screen.queryByTestId("thinking-level-pill")).not.toBeInTheDocument();
  });

  it("supports keyboard navigation across menu items and Enter-to-select from search", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value=""
        onChange={onChange}
      />,
    );

    await user.click(screen.getByTestId("unified-model-picker-trigger"));
    const search = screen.getByTestId("unified-model-picker-search");
    await user.type(search, "claude");
    await user.keyboard("{Enter}");
    expect(onChange).toHaveBeenCalledWith(
      "claude-opus-4-6",
      expect.objectContaining({ model_name: "claude-opus-4-6" }),
    );
  });

  it("does not nest a passed interactive customTrigger element inside an outer role=button wrapper (P2-2)", () => {
    render(
      <UnifiedModelPicker
        models={SAMPLE_MODELS}
        value="gpt-5.4"
        onChange={vi.fn()}
        customTrigger={<button type="button" data-testid="inner-custom-btn">Pick model</button>}
      />,
    );
    const innerBtn = screen.getByTestId("inner-custom-btn");
    expect(innerBtn.parentElement?.getAttribute("role")).not.toBe("button");
    expect(innerBtn.parentElement?.getAttribute("tabindex")).toBeNull();
    fireEvent.click(innerBtn);
    expect(screen.getByTestId("provider-chips-bar")).toBeInTheDocument();
  });


  it("renders virtualized rows immediately on first open with 80 preloaded models (P1-7)", () => {
    const manyModels = Array.from({ length: 80 }, (_, idx) => ({
      model_name: `model-${idx}`,
      providers: idx % 2 === 0 ? "openai" : "anthropic",
      is_available: true,
    }));
    render(
      <UnifiedModelPicker
        models={manyModels}
        value="model-0"
        onChange={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByTestId("unified-model-picker-trigger"));
    expect(screen.getByTestId("model-picker-row-model-0")).toBeInTheDocument();
  });

});
