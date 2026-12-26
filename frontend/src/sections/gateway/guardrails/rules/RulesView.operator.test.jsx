import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RulesView from "./RulesView";

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, isLoading: false }),
}));
const okOrgConfig = {
  data: { guardrails: { enabled: false, checks: [] } },
  isLoading: false,
  isError: false,
};
const mockUseOrgConfig = vi.fn(() => okOrgConfig);
vi.mock("../../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => mockUseOrgConfig(),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      guardrail_pipeline: {
        enabled: true,
        fail_open: false,
        mode: "sequential",
        operator_checks: [
          {
            name: "pii-detection",
            stage: "pre",
            action: "block",
            enabled: true,
          },
        ],
      },
    },
    isLoading: false,
  }),
}));
vi.mock("../hooks/useGuardrailKpis", () => ({
  useGuardrailKpis: () => ({
    overview: { isLoading: false },
    rules: { isError: false, isLoading: false, data: [] },
    items: [],
  }),
}));
vi.mock("../hooks/useGuardrailFeedback", () => ({
  useGuardrailFeedbackSummary: () => ({
    data: null,
    isError: false,
    isLoading: false,
  }),
}));
vi.mock("../hooks/useRuleActions", () => ({
  useRuleActions: () => ({
    toggle: vi.fn(),
    saveTarget: vi.fn(),
    remove: vi.fn(),
    saving: false,
    busyName: null,
  }),
}));

describe("RulesView operator guardrails", () => {
  it("renders node-level operator guardrails read-only and suppresses empty state", () => {
    render(<RulesView gatewayId="gw-1" />);
    expect(
      screen.getByTestId("operator-guardrails-section"),
    ).toBeInTheDocument();
    expect(screen.getByText("Set by the gateway operator")).toBeInTheDocument();
    expect(screen.getByText("PII detection")).toBeInTheDocument();
    expect(screen.getByText(/Operator-managed/)).toBeInTheDocument();
    expect(screen.queryByText("No guardrails")).not.toBeInTheDocument();
  });

  it("names a saved rule that cannot run above the list", () => {
    const reason =
      "Check 'small-model-only': its expression cannot run: a value is missing at the end";
    mockUseOrgConfig.mockReturnValue({
      ...okOrgConfig,
      data: {
        guardrails: {
          rules: [
            {
              name: "small-model-only",
              enabled: true,
              action: "block",
              config: { expression: "request.model ==" },
            },
          ],
        },
        guardrail_unrunnable_checks: [reason],
      },
    });
    render(<RulesView gatewayId="gw-1" />);
    expect(screen.getByTestId("guardrail-checks-cannot-run")).toHaveTextContent(
      reason,
    );
    mockUseOrgConfig.mockReturnValue(okOrgConfig);
  });

  it("keeps the same hooks when the org config moves between error and success", () => {
    mockUseOrgConfig.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      refetch: vi.fn(),
    });
    const { rerender } = render(<RulesView gatewayId="gw-1" />);
    expect(
      screen.getByText("Guardrails could not be loaded"),
    ).toBeInTheDocument();

    mockUseOrgConfig.mockReturnValue(okOrgConfig);
    rerender(<RulesView gatewayId="gw-1" />);
    expect(
      screen.queryByText("Guardrails could not be loaded"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByTestId("operator-guardrails-section"),
    ).toBeInTheDocument();

    mockUseOrgConfig.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      refetch: vi.fn(),
    });
    rerender(<RulesView gatewayId="gw-1" />);
    expect(
      screen.getByText("Guardrails could not be loaded"),
    ).toBeInTheDocument();
    mockUseOrgConfig.mockReturnValue(okOrgConfig);
  });
});
