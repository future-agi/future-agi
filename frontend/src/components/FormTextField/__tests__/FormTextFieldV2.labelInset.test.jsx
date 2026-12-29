import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import FormTextFieldV2 from "../FormTextFieldV2";

function Form() {
  const { control } = useForm();
  return (
    <div>
      <FormTextFieldV2 control={control} fieldName="a" label="Plain field" />
      <FormTextFieldV2
        control={control}
        fieldName="b"
        label="Select field"
        select
        SelectProps={{ native: true }}
        InputLabelProps={{ shrink: true }}
      >
        <option value="">Pick</option>
      </FormTextFieldV2>
    </div>
  );
}

const labelOf = (text) => screen.getByText(text, { selector: "label" });

describe("FormTextFieldV2 label", () => {
  it("starts flush with the field edge and the section text above it", () => {
    render(<Form />);
    expect(labelOf("Plain field").style.paddingLeft).toBe("0px");
  });

  it("keeps that when a caller passes its own InputLabelProps", () => {
    render(<Form />);
    expect(labelOf("Select field").style.paddingLeft).toBe("0px");
    expect(labelOf("Select field").style.paddingLeft).toBe(
      labelOf("Plain field").style.paddingLeft,
    );
  });
});
