// @vitest-environment jsdom
import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { CellValueChange } from "../ChangeParts";

const PNG_A = "https://cdn.example.com/a/old-photo.png";
const PNG_B = "https://cdn.example.com/b/new-photo.png";

const view = (before, after) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <CellValueChange before={before} after={after} />
    </ThemeProvider>,
  );

const struck = (el) => {
  for (let n = el; n; n = n.parentElement) {
    const cs = getComputedStyle(n);
    if (
      `${cs.textDecorationLine} ${cs.textDecoration}`.includes("line-through")
    )
      return true;
  }
  return false;
};

describe("Save version cell change reads before then after", () => {
  it("shows the old text struck through and the new text plain", () => {
    view("hello there", "hello world");
    const before = screen.getByTestId("cell-before");
    const after = screen.getByTestId("cell-after");
    expect(within(before).getByText("hello there")).toBeTruthy();
    expect(struck(within(before).getByText("hello there"))).toBe(true);
    expect(within(after).getByText("hello world")).toBeTruthy();
    expect(struck(within(after).getByText("hello world"))).toBe(false);
  });

  it("shows empty for an empty before and for an empty after", () => {
    const first = view("", "fresh");
    expect(
      within(screen.getByTestId("cell-before")).getByText("empty"),
    ).toBeTruthy();
    first.unmount();
    view("gone", null);
    expect(
      within(screen.getByTestId("cell-after")).getByText("empty"),
    ).toBeTruthy();
  });

  it("shows a thumbnail on both sides for an image change", () => {
    view(PNG_A, PNG_B);
    const b = within(screen.getByTestId("cell-before")).getByRole("img");
    const a = within(screen.getByTestId("cell-after")).getByRole("img");
    expect(b.getAttribute("src")).toBe(PNG_A);
    expect(a.getAttribute("src")).toBe(PNG_B);
  });

  it("shows empty beside the thumbnail when an image is added", () => {
    view(null, PNG_B);
    expect(
      within(screen.getByTestId("cell-before")).getByText("empty"),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("cell-after")).getByRole("img"),
    ).toBeTruthy();
  });
});
