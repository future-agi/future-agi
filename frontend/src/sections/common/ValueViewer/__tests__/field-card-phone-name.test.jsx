// @vitest-environment jsdom
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import FieldCard from "../FieldCard";

afterEach(cleanup);

const show = (name) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <FieldCard name={name} role="input" dataType="text" value="Why?" />
    </ThemeProvider>,
  );

describe("Field card header", () => {
  it("lets a long field name wrap instead of cutting it to an ellipsis", () => {
    show("customer_question_text");
    const name = screen.getByText("customer_question_text");
    expect(getComputedStyle(name).textOverflow).not.toBe("ellipsis");
    expect(getComputedStyle(name).whiteSpace).not.toBe("nowrap");
  });

  it("wraps its header row so the chips and actions drop below a long name", () => {
    show("customer_question_text");
    const header = screen.getByText("customer_question_text").parentElement;
    expect(getComputedStyle(header).flexWrap).toBe("wrap");
  });

  it("keeps the same header slots for an empty value as for a filled one", () => {
    const one = render(
      <ThemeProvider theme={createTheme()}>
        <FieldCard
          name="notes"
          role="input"
          dataType="text"
          value=""
          actions={<span data-testid="more">more</span>}
        />
      </ThemeProvider>,
    );
    const empty = one.getByTestId("field-card-notes");
    expect(empty.querySelector("[data-testid=field-copy-slot]")).not.toBeNull();
    one.unmount();
    const two = render(
      <ThemeProvider theme={createTheme()}>
        <FieldCard
          name="notes"
          role="input"
          dataType="text"
          value="hello"
          actions={<span data-testid="more">more</span>}
        />
      </ThemeProvider>,
    );
    expect(
      two
        .getByTestId("field-card-notes")
        .querySelector("[data-testid=field-copy-slot]"),
    ).not.toBeNull();
  });
});
