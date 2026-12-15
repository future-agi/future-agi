import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import GuardrailConfigTab from "./GuardrailConfigTab";

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 15 }),
}));

const NOT_SET_CAPTION =
  "Not set for this organization, so the gateway's own default timeout applies.";

describe("GuardrailConfigTab timeout default", () => {
  it("shows an empty field and caption when no timeout is set, without calling onChange", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {} }}
        onChange={onChange}
        nodePipeline={{ enabled: true }}
      />,
    );

    expect(screen.getByLabelText("Timeout (ms)")).toHaveValue(null);
    expect(screen.getByText(NOT_SET_CAPTION)).toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
  });

  it.each([{ timeout_ms: 2000 }, { timeoutMs: 2000 }])(
    "shows a stored timeout from %j without the unset caption",
    (stored) => {
      render(
        <GuardrailConfigTab
          guardrails={{ checks: {}, ...stored }}
          onChange={vi.fn()}
          nodePipeline={{ enabled: true }}
        />,
      );

      expect(screen.getByLabelText("Timeout (ms)")).toHaveValue(2000);
      expect(screen.queryByText(NOT_SET_CAPTION)).not.toBeInTheDocument();
    },
  );

  it.each([{ timeout_ms: 2000 }, { timeoutMs: 2000 }])(
    "clearing the timeout removes timeout_ms and timeoutMs instead of writing 0 (%j)",
    (stored) => {
      const onChange = vi.fn();
      render(
        <GuardrailConfigTab
          guardrails={{ checks: {}, ...stored }}
          onChange={onChange}
          nodePipeline={{ enabled: true }}
        />,
      );

      fireEvent.change(screen.getByLabelText("Timeout (ms)"), {
        target: { value: "" },
      });

      expect(onChange).toHaveBeenCalledTimes(1);
      const next = onChange.mock.calls[0][0];
      expect(next).not.toHaveProperty("timeout_ms");
      expect(next).not.toHaveProperty("timeoutMs");
      expect(next.timeout_ms).not.toBe(0);
    },
  );

  it("writes a numeric timeout_ms when a value is entered", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{ checks: {} }}
        onChange={onChange}
        nodePipeline={{ enabled: true }}
      />,
    );

    fireEvent.change(screen.getByLabelText("Timeout (ms)"), {
      target: { value: "3000" },
    });

    expect(onChange).toHaveBeenCalledTimes(1);
    expect(onChange.mock.calls[0][0].timeout_ms).toBe(3000);
  });
});
