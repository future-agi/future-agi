import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider } from "@mui/material/styles";

import { faTestTheme } from "../../../__tests__/faTheme";
import GatewayFilterBar from "../GatewayFilterBar";
import SectionHeader from "../../SectionHeader";

const wrap = (ui) =>
  render(<ThemeProvider theme={faTestTheme("light")}>{ui}</ThemeProvider>);

// Controls ruling (A3/A4): a page's buttons and inputs are 32 px high.
describe("page controls are 32 px (G2b)", () => {
  it("the filter bar's search field is 32 px, not 30", () => {
    wrap(<GatewayFilterBar search="" onSearchChange={() => {}} />);
    const root = screen.getByRole("textbox").closest(".MuiOutlinedInput-root");
    const rule = Array.from(document.querySelectorAll("style"))
      .map((s) => s.textContent)
      .join("\n");
    expect(window.getComputedStyle(root).height).toBe("32px");
    expect(rule).not.toMatch(/\.MuiOutlinedInput-root\{[^}]*height:30px/);
  });

  it("a header action is a default (medium, 32 px) button unless it asks otherwise", () => {
    wrap(
      <SectionHeader
        title="T"
        actions={[{ label: "Do it", onClick: () => {} }]}
      />,
    );
    const button = screen.getByRole("button", { name: "Do it" });
    expect(button).not.toHaveClass("MuiButton-sizeSmall");
    expect(button).toHaveClass("MuiButton-sizeMedium");
  });
});
