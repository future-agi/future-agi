import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

import { renderPage } from "./helpers";
import { catalogEntry } from "../catalog";
import { formToConfig, formValuesFor } from "../catalog/form-model";
import GuardrailConfigTab, {
  GUARDRAIL_CHECKS,
} from "../../settings/GuardrailConfigTab";
import GuardrailCheckDialog from "../../settings/GuardrailCheckDialog";

vi.mock("src/utils/logger", () => ({ logger: { warn: vi.fn() } }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: null }),
}));

describe("Org-level Input Validation guardrail (C0847) & regex comma preservation", () => {
  it("lists Input validation in the Org config Guardrails tab and opens its Configure dialog", async () => {
    renderPage(
      <GuardrailConfigTab guardrails={{ checks: {} }} onChange={vi.fn()} />,
    );
    const label = screen.getByText("Input validation");
    const card = label.closest(".MuiCard-root");
    expect(card).not.toBeNull();
    fireEvent.click(within(card).getByRole("button", { name: /Configure Input validation/i }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText(/Deny regex patterns/i)).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/Require regex patterns/i)).toBeInTheDocument();
    expect(within(dialog).getByLabelText(/Max message length/i)).toBeInTheDocument();
  });

  it("preserves regex quantifier commas like a{2,4} on save and round-trip without splitting on commas", () => {
    const meta = catalogEntry("input-validation");
    expect(meta).not.toBeNull();
    const cfg = formToConfig(meta, {
      deny_patterns: "a{2,4}\n(?i)token-[0-9]{1,3}",
      require_patterns: "^ticket-[0-9]{2,6}$",
      min_message_length: "5",
      max_message_length: "500",
      max_total_length: "",
    });
    expect(cfg).toEqual({
      deny_patterns: ["a{2,4}", "(?i)token-[0-9]{1,3}"],
      require_patterns: ["^ticket-[0-9]{2,6}$"],
      min_message_length: 5,
      max_message_length: 500,
    });

    const reopened = formValuesFor(meta, { config: cfg }, () => "block");
    expect(reopened.fields.deny_patterns).toBe("a{2,4}\n(?i)token-[0-9]{1,3}");
    expect(reopened.fields.require_patterns).toBe("^ticket-[0-9]{2,6}$");
  });

  it("saves input-validation via GuardrailCheckDialog keeping regex commas intact and rejecting invalid regexes", async () => {
    const onSave = vi.fn();
    const meta = GUARDRAIL_CHECKS.find((c) => c.name === "input-validation");
    renderPage(
      <GuardrailCheckDialog
        open
        onClose={vi.fn()}
        onSave={onSave}
        checkName="input-validation"
        initialData={null}
        providerMeta={meta}
      />,
    );

    const denyInput = screen.getByLabelText(/Deny regex patterns/i);
    fireEvent.change(denyInput, { target: { value: "[unterminated" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).not.toHaveBeenCalled();

    fireEvent.change(denyInput, { target: { value: "a{2,4}\nsecret_[0-9]{2,5}" } });
    const maxInput = screen.getByLabelText(/Max message length/i);
    fireEvent.change(maxInput, { target: { value: "256" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(onSave).toHaveBeenCalledWith(
      "input-validation",
      expect.objectContaining({
        enabled: true,
        action: "block",
        config: expect.objectContaining({
          deny_patterns: ["a{2,4}", "secret_[0-9]{2,5}"],
          max_message_length: 256,
        }),
      }),
    );
  });
});
