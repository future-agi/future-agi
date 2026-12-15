import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { render as renderWithProviders } from "src/utils/test-utils";

import GuardrailCheckDialog from "./GuardrailCheckDialog";
import GuardrailConfigTab from "./GuardrailConfigTab";
import EditGuardrailDialog from "../guardrails/EditGuardrailDialog";
import { GUARDRAIL_CHECKS } from "./guardrailChecks";

// The Settings tab offers Configure to an Owner or Admin only.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));

const mutateMock = vi.fn();
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useUpdateGuardrail: () => ({
    mutate: mutateMock,
    isPending: false,
    isError: false,
  }),
}));

describe("OME-1851: PII remediation saves config.remediation in Rules/Settings editors", () => {
  it("saves config.remediation=mask from GuardrailCheckDialog while preserving existing entities", () => {
    const onSave = vi.fn();
    const piiMeta = GUARDRAIL_CHECKS.find((c) => c.name === "pii-detection");
    render(
      <GuardrailCheckDialog
        open
        onClose={vi.fn()}
        onSave={onSave}
        checkName="pii-detection"
        initialData={{
          enabled: true,
          action: "warn",
          config: { entities: ["ssn"] },
        }}
        providerMeta={piiMeta}
      />,
    );

    fireEvent.mouseDown(screen.getByLabelText(/PII Remediation/i));
    fireEvent.click(
      screen.getByRole("option", { name: /Mask \(replace with \*\*\*\)/i }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));

    expect(onSave).toHaveBeenCalledTimes(1);
    const [checkName, saved] = onSave.mock.calls[0];
    expect(checkName).toBe("pii-detection");
    expect(saved.action).toBe("warn");
    expect(saved.config).toEqual({
      entities: ["ssn"],
      remediation: "mask",
    });
  });

  it("saves config.remediation=mask from EditGuardrailDialog for pii-detection rules", () => {
    mutateMock.mockReset();
    render(
      <EditGuardrailDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        guardrail={{
          name: "pii-detection",
          action: "log",
          stage: "pre",
          config: { entities: ["email"] },
        }}
      />,
    );

    fireEvent.mouseDown(screen.getByLabelText(/PII Remediation/i));
    fireEvent.click(
      screen.getByRole("option", { name: /Mask \(replace with \*\*\*\)/i }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));

    expect(mutateMock).toHaveBeenCalledTimes(1);
    const [payload] = mutateMock.mock.calls[0];
    expect(payload.name).toBe("pii-detection");
    expect(payload.config.config).toEqual({
      entities: ["email"],
      remediation: "mask",
    });
  });

  it("clears a stored remediation from GuardrailCheckDialog through GuardrailConfigTab when None is picked", async () => {
    const onChange = vi.fn();
    renderWithProviders(
      <GuardrailConfigTab
        guardrails={{
          checks: {
            "pii-detection": {
              enabled: true,
              action: "warn",
              config: { remediation: "redact" },
            },
          },
        }}
        onChange={onChange}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Configure PII detection" }),
    );
    const dialog = await screen.findByRole("dialog");

    fireEvent.mouseDown(within(dialog).getByLabelText(/PII Remediation/i));
    fireEvent.click(
      screen.getByRole("option", { name: /None \(detect only\)/i }),
    );
    fireEvent.click(within(dialog).getByRole("button", { name: /^save$/i }));

    expect(onChange).toHaveBeenCalledTimes(1);
    const saved = onChange.mock.calls[0][0].checks["pii-detection"];
    expect(saved.action).toBe("warn");
    expect(saved.config).toEqual({});
    expect(saved.config).not.toHaveProperty("remediation");
  });

  it("sends an empty check config from EditGuardrailDialog when remediation goes back to None", () => {
    mutateMock.mockReset();
    render(
      <EditGuardrailDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        guardrail={{
          name: "pii-detection",
          action: "log",
          stage: "pre",
          config: { remediation: "redact" },
        }}
      />,
    );

    fireEvent.mouseDown(screen.getByLabelText(/PII Remediation/i));
    fireEvent.click(
      screen.getByRole("option", { name: /None \(detect only\)/i }),
    );
    fireEvent.click(screen.getByRole("button", { name: /^save$/i }));

    expect(mutateMock).toHaveBeenCalledTimes(1);
    const [payload] = mutateMock.mock.calls[0];
    expect(payload.config).toHaveProperty("config");
    expect(payload.config.config).toEqual({});
  });
});
