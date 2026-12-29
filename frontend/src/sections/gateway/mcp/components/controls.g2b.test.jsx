import React from "react";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import FilterSelect from "./FilterSelect";
import MCPStatusBanner from "../MCPStatusBanner";

// G2b (A3/A4): a page-level filter uses the theme's small field, never a
// restyled height. Only a dense table's cells use the compact size.

describe("MCP page controls (G2b)", () => {
  it("keeps a filter select at the theme small size", () => {
    const { container } = renderMcp(
      <FilterSelect
        label="Outcome"
        value=""
        onChange={() => {}}
        options={[{ value: "a", label: "A" }]}
      />,
    );
    const root = container.querySelector(".MuiOutlinedInput-root");
    expect(root.className).toMatch(/MuiInputBase-sizeSmall/);
  });

  it("does not shrink a page-level button to the compact size", () => {
    renderMcp(<MCPStatusBanner isError onRetry={() => {}} />);
    const buttons = screen.getAllByRole("button", { name: "Try again" });
    expect(buttons).toHaveLength(1);
    buttons.forEach((button) =>
      expect(button.className).not.toMatch(/MuiButton-size(Small|Large)/),
    );
  });
});
