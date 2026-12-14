import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "src/utils/test-utils";
import GuardrailManagementSection from "./GuardrailManagementSection";

let mockGatewayConfig = { data: null, isLoading: false };

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useParams: () => ({ tab: undefined }),
    useNavigate: () => vi.fn(),
  };
});

vi.mock("../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({ data: { guardrails: { enabled: false, rules: [] } }, isLoading: false }),
  useCreateOrgConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => mockGatewayConfig,
  useToggleGuardrail: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gateway-1", isLoading: false }),
}));

vi.mock("./GuardrailAnalyticsTab", () => ({ default: () => <div /> }));
vi.mock("./FeedbackSummaryCard", () => ({ default: () => <div /> }));
vi.mock("./EditGuardrailDialog", () => ({ default: () => null }));
vi.mock("../settings/GuardrailConfigTab", () => ({ default: () => <div /> }));

describe("GuardrailManagementSection operator guardrails", () => {
  beforeEach(() => {
    mockGatewayConfig = {
      data: {
        gateway: {
          status: "healthy",
          operator_guardrails: [
            { name: "pii-detection", stage: "pre", action: "block", enabled: true },
          ],
        },
      },
      isLoading: false,
    };
  });

  it("renders read-only operator guardrails and suppresses the empty state", () => {
    render(<GuardrailManagementSection />);
    expect(screen.getByTestId("operator-guardrails-section")).toBeInTheDocument();
    expect(screen.getByText("Set by the gateway operator")).toBeInTheDocument();
    expect(screen.getByText("pii-detection")).toBeInTheDocument();
    expect(screen.getByText("Operator-managed")).toBeInTheDocument();
    expect(screen.queryByText(/No guardrails configured/i)).not.toBeInTheDocument();
  });
});
