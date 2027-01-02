import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { NameCell } from "../DatasetListCells";

// Dataset names read at medium weight (500), not semibold (22 Dec).
describe("dataset list name", () => {
  it("is medium weight", () => {
    render(<NameCell row={{ id: "d1", name: "Loan Customer Data" }} />);
    const name = screen.getByTitle("Loan Customer Data");
    expect(getComputedStyle(name).fontWeight).toBe("500");
  });
});
