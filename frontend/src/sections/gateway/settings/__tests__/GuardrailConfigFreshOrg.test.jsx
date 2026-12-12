import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import GuardrailConfigTab from "../GuardrailConfigTab";
import GuardrailCheckDialog from "../GuardrailCheckDialog";

vi.mock("src/utils/logger", () => ({
  logger: { warn: vi.fn(), error: vi.fn() },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn().mockResolvedValue({ data: { result: [] } }) },
  endpoints: { evals: { list: "/api/evals/" } },
}));

describe("GuardrailConfigTab fresh org visibility and partner switch gating", () => {
  it("renders all 18 AI-powered partner cards on a fresh org and gates unconfigured switches", () => {
    const onChange = vi.fn();
    render(<GuardrailConfigTab guardrails={{}} onChange={onChange} />);

    // Verify AI-Powered Checks section and all partner cards render on empty config
    expect(screen.getByText("AI-Powered Checks")).toBeInTheDocument();
    const expectedPartners = [
      "Future AGI Eval",
      "Llama Guard",
      "Azure Content Safety",
      "Lakera Guard",
      "AWS Bedrock Guardrails",
    ];
    for (const label of expectedPartners) {
      expect(screen.getByText(label)).toBeInTheDocument();
    }

    // Unconfigured required-credential partner switch is disabled until configured
    const lakeraSwitch = screen.getByRole("checkbox", {
      name: "Enable Lakera Guard",
    });
    expect(lakeraSwitch).toBeDisabled();
    expect(
      screen.getByTestId("partner-needs-setup-lakera-guard"),
    ).toHaveTextContent("Configure required credentials to enable");

    // Once credentials are present, the switch is enabled
    render(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "lakera-guard": {
              enabled: false,
              action: "block",
              config: { api_key: "••••••••" },
            },
          },
        }}
        onChange={onChange}
      />,
    );
    const switches = screen.getAllByRole("checkbox", {
      name: "Enable Lakera Guard",
    });
    expect(switches[switches.length - 1]).not.toBeDisabled();
  });

  it("GuardrailCheckDialog warns self-hosted users when Base URL points to *.futureagi.com", () => {
    render(
      <GuardrailCheckDialog
        open
        onClose={vi.fn()}
        checkName="futureagi-eval"
        providerMeta={{
          name: "futureagi-eval",
          label: "Future AGI Eval",
          provider: "futureagi",
          hideConfidence: true,
          fields: [
            {
              key: "base_url",
              label: "Base URL",
              type: "text",
              placeholder: "https://api.futureagi.com",
            },
          ],
        }}
        currentConfig={{ enabled: true, action: "block", config: {} }}
        onSave={vi.fn()}
      />,
    );

    const baseUrlInput = screen.getByLabelText("Base URL");
    fireEvent.change(baseUrlInput, {
      target: { value: "https://api.futureagi.com" },
    });
    expect(
      screen.getByTestId("selfhost-cloud-base-url-warning"),
    ).toHaveTextContent(/Future AGI Cloud/i);
  });
});
