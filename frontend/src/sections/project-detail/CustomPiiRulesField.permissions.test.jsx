import React from "react";
import { render, screen } from "@testing-library/react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import CustomPiiRulesField from "./CustomPiiRulesField";

function Harness({ disabled }) {
  const { control } = useForm({
    defaultValues: {
      piiCustomRules: [
        { name: "emp", regex: "EMP-[0-9]{6}", replacement: "<EMPLOYEE_ID>" },
      ],
    },
  });
  return (
    <CustomPiiRulesField control={control} errors={{}} disabled={disabled} />
  );
}

Harness.propTypes = { disabled: PropTypes.bool };

describe("CustomPiiRulesField follows edit permission", () => {
  it("lets a user who cannot edit read the rules but not change them", () => {
    render(<Harness disabled />);

    expect(screen.getByRole("button", { name: "Add rule" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Remove rule 1" }),
    ).toBeDisabled();
    for (const aria of ["name", "pattern", "replacement"]) {
      expect(screen.getByLabelText(`Rule 1 ${aria}`)).toBeDisabled();
    }
    expect(screen.getByLabelText("Rule 1 pattern")).toHaveValue("EMP-[0-9]{6}");
    // Trying a sample against the shown rules changes nothing, so it stays on.
    expect(screen.getByLabelText("Sample text")).toBeEnabled();
  });

  it("lets a user who can edit add, change and remove rules", () => {
    render(<Harness disabled={false} />);

    expect(screen.getByRole("button", { name: "Add rule" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Remove rule 1" })).toBeEnabled();
    expect(screen.getByLabelText("Rule 1 name")).toBeEnabled();
  });
});
