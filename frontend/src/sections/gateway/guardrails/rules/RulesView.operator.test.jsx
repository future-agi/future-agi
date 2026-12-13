import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RulesView from "./RulesView";

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, isLoading: false }),
}));
vi.mock("../../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: { guardrails: { enabled: false, checks: [] } }, isLoading: false }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: {
      guardrail_pipeline: {
        enabled: true,
        fail_open: false,
        mode: "sequential",
        operator_checks: [
          { name: "pii-detection", stage: "pre", action: "block", enabled: true },
        ],
      },
    },
    isLoading: false,
  }),
}));
vi.mock("../hooks/useGuardrailKpis", () => ({
  useGuardrailKpis: () => ({ overview: { isLoading: false }, rules: { isError: false, isLoading: false, data: [] }, items: [] }),
}));
vi.mock("../hooks/useGuardrailFeedback", () => ({
  useGuardrailFeedbackSummary: () => ({ data: null, isError: false, isLoading: false }),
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
    expect(screen.getByTestId("operator-guardrails-section")).toBeInTheDocument();
    expect(screen.getByText("Set by the gateway operator")).toBeInTheDocument();
    expect(screen.getByText("pii-detection")).toBeInTheDocument();
    expect(screen.getByText("Operator-managed")).toBeInTheDocument();
    expect(screen.queryByText("No guardrails")).not.toBeInTheDocument();
  });
});
