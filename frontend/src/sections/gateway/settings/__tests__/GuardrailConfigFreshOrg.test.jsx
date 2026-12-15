import React from "react";
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, within } from "src/utils/test-utils";
import GuardrailConfigTab from "../GuardrailConfigTab";

vi.mock("src/utils/logger", () => ({
  logger: {
    warn: vi.fn(),
  },
}));

vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

describe("GuardrailConfigTab fresh-org partner visibility (OME-1509)", () => {
  it("lists AI-powered partner checks on a fresh org with empty guardrails and gates enable toggle until configured", () => {
    const onChange = vi.fn();
    render(<GuardrailConfigTab guardrails={{}} onChange={onChange} />);

    expect(screen.getByText("AI-powered checks")).toBeInTheDocument();

    const lakeraCard = screen.getByTestId("guardrail-card-lakera-guard");
    expect(lakeraCard).toBeInTheDocument();
    expect(
      within(lakeraCard).getByTestId("partner-needs-setup-lakera-guard"),
    ).toHaveTextContent(/Configure required credentials to enable/i);

    const toggle = within(lakeraCard).getByRole("checkbox", {
      name: /Turn Lakera Guard on or off/i,
    });
    expect(toggle).toBeDisabled();

    // Configure button remains clickable so fresh orgs can enter credentials
    const configureBtn = within(lakeraCard).getByRole("button", {
      name: /Configure Lakera Guard/i,
    });
    expect(configureBtn).not.toBeDisabled();
    fireEvent.click(configureBtn);
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("enables the partner toggle once credentials are configured", () => {
    const onChange = vi.fn();
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "lakera-guard": {
              enabled: false,
              api_key: "test-key-configured",
            },
          },
        }}
        onChange={onChange}
      />,
    );

    const lakeraCard = screen.getByTestId("guardrail-card-lakera-guard");
    expect(
      within(lakeraCard).queryByTestId("partner-needs-setup-lakera-guard"),
    ).toBeNull();
    const toggle = within(lakeraCard).getByRole("checkbox", {
      name: /Turn Lakera Guard on or off/i,
    });
    expect(toggle).not.toBeDisabled();
  });
});
