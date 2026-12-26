import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";

vi.mock("src/components/iconify", () => ({
  default: () => <span data-testid="icon" />,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-icon" />,
}));

vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), info: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

import RenderMeta from "../RenderMeta";
import OutputMeta from "src/sections/workbench/createPrompt/Playground/OutputSection/OutputMeta";

// A click on .render-meta-copy does not open the row (DevelopDataV2).
it("marks only the copy icon of the time, tokens and cost strip", () => {
  const { container } = render(
    <RenderMeta
      originType="evaluation"
      meta={{ response_time_ms: 131, token_count: 14 }}
    />,
  );
  const copy = container.querySelector(".render-meta .render-meta-copy");
  expect(copy).not.toBeNull();
  expect(copy.querySelectorAll('[data-testid="icon"]')).toHaveLength(1);
  expect(copy.textContent).toBe("");
  expect(container.textContent).toContain("131 ms");
});

describe("Unknown model pricing renders 'Price unknown' instead of $0 / <0.1 / null", () => {
  it("RenderMeta displays 'Price unknown' for text and run_prompt cells with null total_cost or unknown pricing_source", () => {
    const { rerender } = render(
      <RenderMeta
        originType="text"
        meta={{
          responseTimeMs: 420,
          tokenCount: 150,
          cost: { total_cost: null, pricing_source: "unknown" },
        }}
      />,
    );
    expect(screen.getByText("Price unknown")).toBeTruthy();

    rerender(
      <RenderMeta
        originType="run_prompt"
        meta={{ responseTimeMs: 300, tokenCount: 100 }}
        valuesInfo={{
          metadata: {
            cost: { total_cost: null, pricing_source: "unknown" },
          },
        }}
      />,
    );
    expect(screen.getByText("Price unknown")).toBeTruthy();

    rerender(
      <RenderMeta
        originType="text"
        meta={{
          responseTimeMs: 120,
          tokenCount: 50,
          cost: { total_cost: 0.0042, pricing_source: "catalog" },
        }}
      />,
    );
    expect(screen.getByText("0.0042")).toBeTruthy();

    rerender(
      <RenderMeta
        originType="text"
        meta={{ responseTimeMs: 120, tokenCount: 50 }}
      />,
    );
    expect(screen.getByText("-")).toBeTruthy();
  });

  it("OutputMeta displays 'Price unknown' instead of '<0.1' when cost is null or pricingSource is unknown", () => {
    const { rerender } = render(
      <OutputMeta
        metadata={{
          responseTime: 1.25,
          tokens: 320,
          cost: null,
          pricingSource: "unknown",
        }}
      />,
    );
    expect(screen.getByText("Price unknown")).toBeTruthy();
    expect(screen.queryByText("<0.1")).toBeNull();

    rerender(
      <OutputMeta
        metadata={{
          responseTime: 0.85,
          tokens: 210,
          cost: 0.02,
          pricingSource: "catalog",
        }}
      />,
    );
    expect(screen.getByText("<0.1")).toBeTruthy();

    rerender(
      <OutputMeta
        metadata={{
          responseTime: 0.85,
          tokens: 210,
          cost: 1.45,
          pricingSource: "catalog",
        }}
      />,
    );
    expect(screen.getByText("1.45")).toBeTruthy();
  });
});
