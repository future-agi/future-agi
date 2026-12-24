import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderPage } from "../../__tests__/helpers";
import CheckField from "../CheckFields";
import {
  PII_REMEDIATION_FIELD,
  PII_REMEDIATION_OPTIONS,
} from "../../../settings/guardrailChecks";

const plainField = {
  key: "mode",
  label: "Policy mode",
  type: "select",
  closedOptions: true,
  options: ["allowlist", "denylist", "audit"],
};

const openOptions = (label) => {
  fireEvent.mouseDown(
    screen.getByRole("combobox", { name: new RegExp(`^${label}`) }),
  );
  return within(screen.getByRole("listbox"))
    .getAllByRole("option")
    .map((option) => option.textContent);
};

describe("select options in a check's fields", () => {
  it("shows a labelled option's label, and lists only the labelled options", () => {
    renderPage(
      <CheckField
        field={PII_REMEDIATION_FIELD}
        value="redact"
        onChange={() => {}}
      />,
    );
    expect(
      screen.getByRole("combobox", {
        name: new RegExp(`^${PII_REMEDIATION_FIELD.label}`),
      }),
    ).toHaveTextContent("Redact (replace with [REDACTED:<type>])");
    expect(openOptions(PII_REMEDIATION_FIELD.label)).toEqual(
      PII_REMEDIATION_OPTIONS.map((option) => option.label),
    );
  });

  it("still lists plain string options as themselves", () => {
    renderPage(
      <CheckField field={plainField} value="audit" onChange={() => {}} />,
    );
    expect(
      screen.getByRole("combobox", {
        name: new RegExp(`^${plainField.label}`),
      }),
    ).toHaveTextContent("audit");
    expect(openOptions(plainField.label)).toEqual(plainField.options);
  });
});
