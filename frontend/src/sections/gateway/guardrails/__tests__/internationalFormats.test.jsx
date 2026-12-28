import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";

import GuardrailCheckDialog from "../../settings/GuardrailCheckDialog";
import { GUARDRAIL_CHECKS } from "../../settings/GuardrailConfigTab";
import PolicyDialog from "../PolicyDialog";
import { catalogEntry } from "../catalog";
import { formToConfig, formValuesFor } from "../catalog/form-model";
import CheckField from "../rules/CheckFields";

const { create, update } = vi.hoisted(() => ({
  create: vi.fn(),
  update: vi.fn(),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({
    data: [{ id: "k1", name: "Staging", keyPrefix: "sk-t", status: "active" }],
  }),
}));
vi.mock("../hooks/useGuardrailPolicies", () => ({
  useCreateGuardrailPolicy: () => ({ mutateAsync: create, isPending: false }),
  useUpdateGuardrailPolicy: () => ({ mutateAsync: update, isPending: false }),
}));

const LABEL = "Phone numbers of all countries, and IBANs with spaces";
const PII = catalogEntry("pii-detection");
const FIELD = PII.fields.find((field) => field.key === "international_formats");
const actionOf = (check) => check.action;

beforeEach(() => {
  create.mockReset().mockResolvedValue({ gateway_synced: true });
  update.mockReset().mockResolvedValue({ gateway_synced: true });
});

// PII detection finds more with this setting. A rule that somebody has goes on as it is,
// also when it is edited, and a new one starts with it.
describe("PII detection of phone numbers and IBANs of all countries", () => {
  it("is on in a new rule and off in one that has no value for it", () => {
    const fresh = formValuesFor(PII, null, actionOf);
    expect(fresh.fields.international_formats).toBe(true);
    expect(formToConfig(PII, fresh.fields)).toEqual({
      international_formats: true,
    });
    // Off is no value, as in a rule from before the setting.
    expect(
      formToConfig(PII, { ...fresh.fields, international_formats: false }),
    ).toEqual({});
    for (const config of [{}, { international_formats: false }, undefined]) {
      const stored = formValuesFor(PII, { action: "block", config }, actionOf);
      expect(stored.fields.international_formats).toBe(false);
    }
  });

  it("stays as it is when another setting of a stored rule is changed", () => {
    for (const config of [
      { entities: ["phone"] },
      { entities: ["phone"], international_formats: true },
    ]) {
      const { fields } = formValuesFor(
        PII,
        { action: "warn", config },
        actionOf,
      );
      expect(
        formToConfig(PII, { ...fields, remediation: "mask" }, config, fields),
      ).toEqual({ ...config, remediation: "mask" });
    }
  });

  it("is a switch that says what each of its places does", async () => {
    const onChange = vi.fn();
    render(<CheckField field={FIELD} value={false} onChange={onChange} />);
    const toggle = screen.getByRole("checkbox", { name: LABEL });
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(/On: also finds .* Off: /);
    await userEvent.click(toggle);
    expect(onChange).toHaveBeenCalledWith(true);
  });

  it("does not come on when an old check is edited in the org config", async () => {
    const onSave = vi.fn();
    const meta = GUARDRAIL_CHECKS.find((c) => c.name === "pii-detection");
    const dialog = (config) => (
      <GuardrailCheckDialog
        open
        onClose={vi.fn()}
        onSave={onSave}
        checkName="pii-detection"
        initialData={{ enabled: true, action: "warn", config }}
        providerMeta={meta}
      />
    );
    render(dialog({ entities: ["phone"] }));
    expect(screen.getByRole("checkbox", { name: LABEL })).not.toBeChecked();
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    expect(onSave.mock.calls[0][1].config).toEqual({ entities: ["phone"] });
  });

  it("can be turned on for an old check, and off again", async () => {
    const onSave = vi.fn();
    const meta = GUARDRAIL_CHECKS.find((c) => c.name === "pii-detection");
    const props = {
      open: true,
      onClose: vi.fn(),
      onSave,
      checkName: "pii-detection",
      providerMeta: meta,
    };
    const { unmount } = render(
      <GuardrailCheckDialog
        {...props}
        initialData={{ enabled: true, action: "warn", config: {} }}
      />,
    );
    await userEvent.click(screen.getByRole("checkbox", { name: LABEL }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    expect(onSave.mock.calls[0][1].config).toEqual({
      international_formats: true,
    });
    unmount();
    render(
      <GuardrailCheckDialog
        {...props}
        initialData={{
          enabled: true,
          action: "warn",
          config: { international_formats: true },
        }}
      />,
    );
    await userEvent.click(screen.getByRole("checkbox", { name: LABEL }));
    await userEvent.click(screen.getByRole("button", { name: /^save$/i }));
    expect(onSave.mock.calls[1][1].config).toEqual({});
  });

  it("stays off in a saved policy of a key that is edited", async () => {
    render(
      <PolicyDialog
        open
        onClose={vi.fn()}
        gatewayId="gateway"
        policy={{
          id: "p1",
          name: "Old policy",
          scope: "key",
          mode: "enforce",
          is_active: true,
          applied_keys: ["k1"],
          checks: [
            {
              name: "pii-detection",
              enabled: true,
              action: "block",
              threshold: 0.8,
              config: { entities: ["phone"] },
            },
          ],
        }}
      />,
    );
    const toggle = screen.getByRole("checkbox", { name: LABEL });
    expect(toggle).not.toBeChecked();
    expect(toggle).toHaveAccessibleDescription(/On: also finds .* Off: /);
    await userEvent.click(
      screen.getByRole("combobox", { name: "PII Detection action" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Log" }));
    await userEvent.click(screen.getByRole("button", { name: "Save policy" }));
    await waitFor(() => expect(update).toHaveBeenCalled());
    expect(JSON.stringify(update.mock.calls[0])).not.toContain(
      "international_formats",
    );
  });
});
