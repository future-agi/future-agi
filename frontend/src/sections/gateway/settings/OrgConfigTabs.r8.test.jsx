import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import GuardrailConfigTab from "./GuardrailConfigTab";
import ProviderConfigTab from "./ProviderConfigTab";
import RoutingConfigTab from "./RoutingConfigTab";

// Org config editor tabs: each section heading is an h3 on the design
// system's m3 type token, in sentence case (below the editor's dialog
// title), and rows that hold
// fields or actions wrap at phone width instead of clipping.

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));
vi.mock("../hooks/useAvailableModels", () => ({
  useAvailableModels: () => ["gpt-4o"],
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({
    data: { providers: [] },
    isSuccess: true,
    refetch: vi.fn(),
  }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1" }),
}));

function expectSectionHeading(name) {
  const heading = screen.getByRole("heading", { name });
  expect(heading.tagName).toBe("H3");
  // Size comes from the theme's type token, never a px override.
  expect(window.getComputedStyle(heading).fontSize).not.toMatch(/px$/);
}

describe("Org config editor tab headings", () => {
  it("Providers heading is an m3 section heading", () => {
    render(<ProviderConfigTab />);
    expectSectionHeading("Providers");
  });

  it("Guardrails headings are sentence case m3 section headings", () => {
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {} }}
        onChange={vi.fn()}
        nodePipeline={{ enabled: true }}
      />,
    );
    expect(screen.queryByText("Rule-Based Checks")).toBeNull();
    expectSectionHeading("Rule-based checks");
  });

  it("Routing headings are m3 section headings", () => {
    render(<RoutingConfigTab routing={{}} onChange={vi.fn()} />);
    expectSectionHeading("Model fallback chains");
    expectSectionHeading("Advanced routing");
  });
});

describe("Guardrails tab at phone width", () => {
  it("wraps the pipeline settings so the Timeout field is not clipped", () => {
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {} }}
        onChange={vi.fn()}
        nodePipeline={{ enabled: true }}
      />,
    );
    const timeout = screen.getByLabelText("Timeout (ms)");
    const row = timeout.closest('[data-testid="guardrail-pipeline-settings"]');
    expect(row).not.toBeNull();
    expect(window.getComputedStyle(row).flexWrap).toBe("wrap");
  });

  it("lets a check's actions wrap under its name", () => {
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {} }}
        onChange={vi.fn()}
        nodePipeline={{ enabled: true }}
      />,
    );
    const headers = screen.getAllByTestId("guardrail-check-header");
    expect(headers.length).toBeGreaterThan(0);
    for (const header of headers) {
      expect(window.getComputedStyle(header).flexWrap).toBe("wrap");
    }
  });
});
