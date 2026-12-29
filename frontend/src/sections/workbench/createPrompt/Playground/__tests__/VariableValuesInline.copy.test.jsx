import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import VariableValuesInline from "../VariableValuesInline";

// Staging walk (FINDINGS item 8): the Variables line said a variable without
// a value is sent "as written", but the run fills it blank ({{7*7}} came
// back as "CALC END"). The count stays; only the false half changes.
describe("VariableValuesInline: a variable without a value", () => {
  it("says the run leaves it blank, not that it is sent as written", () => {
    render(
      <VariableValuesInline
        names={["7*7"]}
        variableData={{}}
        setVariableData={vi.fn()}
      />,
    );
    const line = screen.getByTestId("prompt-variables-line");
    expect(line).toHaveTextContent(/1 without a value/);
    expect(line).not.toHaveTextContent(/as written/);
    expect(line).toHaveTextContent(/blank/);
  });

  it("updates the missing count while the user fills in a variable", () => {
    const setVariableData = vi.fn();
    render(
      <VariableValuesInline
        names={["name", "city"]}
        variableData={{ name: ["Ada"] }}
        setVariableData={setVariableData}
      />,
    );
    const line = screen.getByTestId("prompt-variables-line");
    const city = screen.getByRole("textbox", { name: "Value of city" });
    expect(line).toHaveTextContent(/1 without a value/);

    fireEvent.change(city, { target: { value: "   " } });
    expect(line).toHaveTextContent(/1 without a value/);

    fireEvent.change(city, { target: { value: "Paris" } });
    expect(setVariableData).not.toHaveBeenCalled();
    expect(line).toHaveTextContent("Values used when you run");
    expect(line).not.toHaveTextContent(/without a value/);
  });

  it("uses the draft for row one and keeps counting values in later rows", () => {
    render(
      <VariableValuesInline
        names={["name", "city"]}
        variableData={{ name: ["Ada", ""], city: ["Paris", "Lyon"] }}
        setVariableData={vi.fn()}
      />,
    );
    const line = screen.getByTestId("prompt-variables-line");
    fireEvent.change(screen.getByRole("textbox", { name: "Value of city" }), {
      target: { value: "" },
    });
    expect(line).toHaveTextContent("Row 1 of 2");

    fireEvent.change(screen.getByRole("textbox", { name: "Value of name" }), {
      target: { value: "" },
    });
    expect(line).toHaveTextContent(/1 without a value/);
  });
});
