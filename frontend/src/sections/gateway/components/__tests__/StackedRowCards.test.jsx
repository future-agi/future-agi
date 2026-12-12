import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import StackedRowCards from "../StackedRowCards";

describe("StackedRowCards without rows", () => {
  it.each([undefined, null, []])("renders an empty list for %s", (rows) => {
    expect(() =>
      render(<StackedRowCards rows={rows} renderTitle={(row) => row.name} />),
    ).not.toThrow();
    expect(screen.getByTestId("stacked-row-cards")).toBeInTheDocument();
    expect(screen.queryByTestId("stacked-row-card")).not.toBeInTheDocument();
  });

  it("renders one card per row", () => {
    render(
      <StackedRowCards
        rows={[{ name: "A" }, { name: "B" }]}
        renderTitle={(row) => row.name}
      />,
    );
    expect(screen.getAllByTestId("stacked-row-card")).toHaveLength(2);
  });
});
