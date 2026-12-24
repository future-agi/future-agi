import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import RulesView from "../RulesView";
import { RuleCell } from "../RuleCells";
import { ruleColumns } from "../rule-columns";

let mockCanEdit = true;
vi.mock("../../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: mockCanEdit, isLoading: false }),
}));

vi.mock("../../../components/useCardLayout", () => ({
  default: () => true,
}));

const mockGuardrails = {
  checks: [
    {
      name: "pii-detection",
      enabled: true,
      action: "block",
      confidence_threshold: 0.8,
      _policy: "pol-123",
      _policy_name: "Prod Safety",
    },
    {
      name: "secret-detection",
      enabled: true,
      action: "block",
      confidence_threshold: 0.8,
    },
    {
      name: "prompt-injection",
      enabled: true,
      action: "warn",
      confidence_threshold: 0.7,
      _policy: "pol-ui",
      _policy_name: "__ui_guardrails__",
    },
    {
      name: "toxicity",
      enabled: true,
      action: "warn",
      confidence_threshold: 0.7,
      _policy: "pol-ui-unnamed",
    },
  ],
};

vi.mock("../../../providers/hooks/useOrgConfig", () => ({
  useOrgConfig: () => ({
    data: { guardrails: mockGuardrails },
    isLoading: false,
    isError: false,
  }),
}));

vi.mock("../../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({
    data: { guardrail_pipeline: { enabled: true } },
    isLoading: false,
  }),
  isSavedButNotApplied: () => false,
}));

vi.mock("../../hooks/useGuardrailKpis", () => ({
  useGuardrailKpis: () => ({
    overview: { isLoading: false },
    rules: { isError: false, isLoading: false, data: [] },
    items: [],
  }),
}));

vi.mock("../../hooks/useGuardrailFeedback", () => ({
  useGuardrailFeedbackSummary: () => ({
    data: null,
    isError: false,
    isLoading: false,
  }),
}));

const mockToggleRule = vi.fn(() => Promise.resolve());
const mockSaveRule = vi.fn(() => Promise.resolve());
const mockRemoveRule = vi.fn(() => Promise.resolve());

vi.mock("../../hooks/useRuleActions", () => ({
  useRuleActions: () => ({
    toggleRule: mockToggleRule,
    saveRule: mockSaveRule,
    removeRule: mockRemoveRule,
    canRemoveRule: true,
    canRemoveRow: (row) => !row?.policyOwned,
    saveTimeout: vi.fn(() => Promise.resolve()),
    isSaving: false,
  }),
}));

describe("RulesView policy-owned guardrails", () => {
  beforeEach(() => {
    mockCanEdit = true;
    mockToggleRule.mockClear();
    mockSaveRule.mockClear();
    mockRemoveRule.mockClear();
  });

  it("renders policy-owned guardrails read-only with a link to the owning policy while keeping unowned guardrails editable", () => {
    render(<RulesView gatewayId="gw-1" />);

    expect(
      screen.queryByRole("checkbox", { name: "PII detection on" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Secret detection on" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Prompt injection on" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Toxicity on" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByText("PII detection"));
    const notice = screen.getByTestId("policy-owned-guardrail-notice");
    expect(notice).toHaveTextContent(
      'This guardrail is managed by policy "Prod Safety" and is read-only here.',
    );
    const link = screen.getByRole("link", { name: "Edit Prod Safety" });
    expect(link).toHaveAttribute(
      "href",
      "/dashboard/gateway/guardrails/policies?policy=pol-123",
    );
    expect(
      screen.queryByRole("button", { name: "Save" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Remove" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Cancel" }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("Close").closest("button")).toBeInTheDocument();
  });

  it("omits the policy edit link for unauthorized users", () => {
    mockCanEdit = false;
    render(<RulesView gatewayId="gw-1" />);

    fireEvent.click(screen.getByText("PII detection"));
    expect(
      screen.getByTestId("policy-owned-guardrail-notice"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: "Edit Prod Safety" }),
    ).not.toBeInTheDocument();
  });

  it("keeps unowned guardrails editable in RuleDrawer", () => {
    render(<RulesView gatewayId="gw-1" />);

    fireEvent.click(screen.getByText("Secret detection"));
    expect(
      screen.queryByTestId("policy-owned-guardrail-notice"),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  it("renders policy ownership caption in RuleCell and read-only status chip in ruleColumns", () => {
    const policyRow = {
      id: "pii-detection",
      label: "PII detection",
      enabled: true,
      policyOwned: true,
      policyOwner: { id: "pol-123", name: "Prod Safety" },
    };
    const StatusCell = ruleColumns({
      onToggle: vi.fn(),
      onSetUp: vi.fn(),
      busy: false,
      canEdit: true,
      enforced: true,
    }).find((col) => col.colId === "status").cellRenderer;

    render(
      <>
        <RuleCell data={policyRow} />
        <StatusCell data={policyRow} />
      </>,
    );

    expect(screen.getByText("Managed by Prod Safety")).toBeInTheDocument();
    expect(screen.getByText("On")).toBeInTheDocument();
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });
});
