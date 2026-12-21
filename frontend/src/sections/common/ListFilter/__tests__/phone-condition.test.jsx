import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, expect, it, vi } from "vitest";
import ListFilterButton from "../ListFilterButton";

const css = () =>
  [...document.querySelectorAll("style")]
    .map((style) => style.textContent)
    .join("");
const cssFor = (node) => {
  const prefix = [...node.classList].find((name) => name.startsWith("css-"));
  return [...css().matchAll(new RegExp(`\\.${prefix}\\{([^}]*)\\}`, "g"))]
    .map((match) => match[1])
    .join(";");
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("gives the value picker its own flexible line in the phone Filter panel", () => {
  vi.stubGlobal("innerWidth", 390);
  const onChange = vi.fn();
  render(
    <ListFilterButton
      fields={[{ id: "dataset", label: "Dataset", type: "categorical" }]}
      facets={{
        dataset: [{ value: "sample", label: "Sample source", count: 1 }],
      }}
      filters={[]}
      onChange={onChange}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Filter" }));
  fireEvent.click(screen.getByRole("button", { name: "Add a condition" }));
  const row = screen.getByTestId("filter-row");
  const value = within(row).getByRole("combobox", { name: "Dataset values" });
  expect(within(row).getByLabelText("Field")).toBeInTheDocument();
  expect(within(row).getByLabelText("Operator")).toBeInTheDocument();
  expect(
    within(row).getByRole("button", { name: "Remove condition" }),
  ).toBeInTheDocument();
  expect(cssFor(row.firstElementChild)).toContain("display:grid");
  expect(cssFor(row.firstElementChild)).toContain("display:flex");
  const picker = value.closest(".MuiAutocomplete-root");
  expect(cssFor(picker.parentElement)).toContain("grid-row:2");
  expect(cssFor(picker)).toMatch(/min-width:0/);
  fireEvent.mouseDown(value);
  fireEvent.click(screen.getByRole("option", { name: /Sample source/ }));
  expect(onChange).toHaveBeenCalledWith([
    expect.objectContaining({
      filter_config: expect.objectContaining({ filter_value: ["sample"] }),
    }),
  ]);
});
