import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";

import FilterSelect from "./FilterSelect";

// A17: a list filter is a plain select whose "All" choice names it ("All
// statuses"); it carries no floating label above the field.
describe("FilterSelect (r6b)", () => {
  it("shows no floating label and names the combobox by its label", () => {
    const { container } = render(
      <FilterSelect
        label="Status"
        value=""
        onChange={vi.fn()}
        options={[{ value: "healthy", label: "Healthy" }]}
        allLabel="All statuses"
      />,
    );
    expect(container.querySelector("label")).toBeNull();
    const combo = screen.getByRole("combobox", { name: "Status" });
    expect(combo).toHaveTextContent("All statuses");
  });

  it("shows the chosen option's label", () => {
    render(
      <FilterSelect
        label="Status"
        value="healthy"
        onChange={vi.fn()}
        options={[{ value: "healthy", label: "Healthy" }]}
        allLabel="All statuses"
      />,
    );
    expect(screen.getByRole("combobox", { name: "Status" })).toHaveTextContent(
      "Healthy",
    );
  });
});
