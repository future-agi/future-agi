import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { AutoRoutingSection } from "./RequestRoutingDetails";
import { faTestTheme } from "../__tests__/faTheme";

const DECISION = {
  model: "anthropic/claude-sonnet-5.5",
  provider: "openrouter",
  task_tier: "complex",
  complexity: 34,
  preference: "balanced",
  needs: ["tools", "structured output"],
  considered: 40,
  ranked: [
    {
      model: "anthropic/claude-sonnet-5.5",
      provider: "openrouter",
      tier: 0.912,
      score: 0.97,
      est_cost_usd: 0.0123,
      latency_ms: 840,
      success_rate: 0.998,
    },
    {
      model: "openai/gpt-5",
      provider: "openrouter",
      tier: 0.88,
      score: 0.9,
      est_cost_usd: 0.01,
    },
  ],
  rejected: [{ model: "meta-llama/llama-3-8b", reason: "no tool support" }],
  fallbacks: ["openai/gpt-5"],
};

const AUTO_META = {
  auto_requested: "auto",
  auto_model: "anthropic/claude-sonnet-5.5",
  auto_task_tier: "complex",
  auto_complexity: "34",
  auto_preference: "balanced",
  auto_eligible: "12",
  auto_considered: "40",
  auto_reason:
    "complex task (complexity 34), needs tools, structured output, balanced preference: 12 of 40 models eligible",
  auto_fallbacks: "openai/gpt-5,google/gemini-3-pro",
  auto_decision: JSON.stringify(DECISION),
};

// Shell contract section 5: below 640 px a table becomes stacked cards (12 px
// padding, radius 8, meta lines on the s2 type token), so nothing scrolls
// sideways.
function stubWidth(width) {
  window.matchMedia = vi.fn((query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!max || width <= parseFloat(max[1])) &&
      (!min || width >= parseFloat(min[1]));
    return {
      matches,
      media: query,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
  });
}

describe("Auto routing ranking below 640 px", () => {
  const original = window.matchMedia;
  afterEach(() => {
    window.matchMedia = original;
  });

  it("is stacked cards at 620 px, not a sideways-scrolling table", () => {
    stubWidth(620);
    const theme = faTestTheme("light");
    render(<AutoRoutingSection log={{ metadata: AUTO_META }} />, { theme });
    expect(screen.queryByRole("table")).toBeNull();
    const list = screen.getByRole("list", { name: "Auto routing ranking" });
    const cards = within(list).getAllByTestId("stacked-row-card");
    expect(cards).toHaveLength(2);
    expect(cards[0]).toHaveStyle({ padding: "12px", borderRadius: "8px" });
    expect(cards[0]).toHaveTextContent("Chosen");
    const meta = within(cards[0]).getByText(
      "Tier 0.91 · Score 0.97 · Est. cost $0.0123 · Latency 840ms · Success 99.8%",
    );
    expect(meta).toHaveStyle({ fontSize: theme.typography.s2.fontSize });
  });

  it("stays a table at 640 px", () => {
    stubWidth(640);
    render(<AutoRoutingSection log={{ metadata: AUTO_META }} />);
    expect(
      screen.getByRole("table", { name: "Auto routing ranking" }),
    ).toBeInTheDocument();
  });
});
