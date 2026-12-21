import React from "react";
import { describe, it, expect } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import ConditionalInput, {
  buildConditionalVariableOptions,
} from "./ConditionalInput";

const allColumns = [
  { headerName: "input", field: "col_input" },
  { headerName: "payload", field: "col_payload" },
];

const jsonSchemas = {
  col_payload: {
    keys: ["user.tier", "items[0].name"],
  },
};

function Harness({ initialCondition = "" }) {
  const { control } = useForm({
    defaultValues: { condition: initialCondition },
  });
  return (
    <ConditionalInput
      control={control}
      fieldName="condition"
      allColumns={allColumns}
      jsonSchemas={jsonSchemas}
    />
  );
}

describe("buildConditionalVariableOptions", () => {
  it("includes top-level columns and nested JSON dot-notation paths", () => {
    const options = buildConditionalVariableOptions(
      allColumns,
      jsonSchemas,
      "payload.",
    );

    expect(options).toEqual([
      {
        label: "payload.user.tier",
        value: "{{payload.user.tier}}",
        isJsonPath: true,
      },
      {
        label: "payload.items[0].name",
        value: "{{payload.items[0].name}}",
        isJsonPath: true,
      },
    ]);
  });

  it("filters dot-notation paths case-insensitively", () => {
    const options = buildConditionalVariableOptions(
      allColumns,
      jsonSchemas,
      "PAYLOAD.USER",
    );

    expect(options).toEqual([
      {
        label: "payload.user.tier",
        value: "{{payload.user.tier}}",
        isJsonPath: true,
      },
    ]);
  });
});

describe("ConditionalInput dot-notation keyboard handling", () => {
  it("keeps manual dot-notation input intact on navigation and Enter when no schema match exists", () => {
    render(<Harness />);
    const textarea = screen.getByPlaceholderText(
      /Type condition here\.\.\./i,
    );

    fireEvent.change(textarea, {
      target: { value: "{{payload.custom.key", selectionStart: 20 },
    });
    fireEvent.keyDown(textarea, { key: "ArrowDown" });
    fireEvent.keyDown(textarea, { key: "ArrowUp" });
    fireEvent.keyDown(textarea, { key: "Enter" });

    expect(textarea).toHaveValue("{{payload.custom.key");
  });
});
