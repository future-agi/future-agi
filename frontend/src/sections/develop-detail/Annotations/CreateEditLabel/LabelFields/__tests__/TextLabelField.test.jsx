import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import TextLabelField from "../TextLabelField";

describe("TextLabelField (uncontrolled)", () => {
  it("shows the length message from the Zod issue instead of crashing", () => {
    render(
      <TextLabelField
        label="Notes"
        settings={{ minLength: 5, maxLength: 100 }}
      />,
    );

    fireEvent.change(screen.getByRole("textbox"), { target: { value: "ab" } });

    expect(
      screen.getByText("Minimum 5 characters required"),
    ).toBeInTheDocument();
  });

  it("shows no error for a value inside the limits", () => {
    render(
      <TextLabelField
        label="Notes"
        settings={{ minLength: 2, maxLength: 10 }}
      />,
    );

    fireEvent.change(screen.getByRole("textbox"), {
      target: { value: "hello" },
    });

    expect(screen.queryByText(/characters required/)).not.toBeInTheDocument();
    expect(screen.queryByText("Validation error")).not.toBeInTheDocument();
  });
});
