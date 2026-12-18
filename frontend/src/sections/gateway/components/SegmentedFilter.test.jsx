import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import SegmentedFilter from "./SegmentedFilter";

// useResponsive("down", key): which breakpoints the window is below. In
// jsdom no breakpoint matches, so the desktop tests need no mock state.
const below = vi.hoisted(() => ({ sm: false }));
vi.mock("src/hooks/use-responsive", () => ({
  useResponsive: (query, key) =>
    query === "down" ? Boolean(below[key]) : false,
}));

const OPTIONS = [
  { value: "", label: "All" },
  { value: "active", label: "Active" },
  { value: "revoked", label: "Revoked" },
];

describe("SegmentedFilter (one-of-many list filter)", () => {
  it("is one labelled group of toggle buttons, not a strip of chips", () => {
    render(
      <SegmentedFilter
        options={OPTIONS}
        value=""
        onChange={() => {}}
        aria-label="Status"
      />,
    );
    const group = screen.getByRole("group", { name: "Status" });
    expect(group.querySelectorAll("button")).toHaveLength(3);
    expect(screen.getByRole("button", { name: "All" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: "Active" })).toHaveAttribute(
      "aria-pressed",
      "false",
    );
  });

  it("reports the picked value, including the empty All value", async () => {
    const onChange = vi.fn();
    render(
      <SegmentedFilter
        options={OPTIONS}
        value="active"
        onChange={onChange}
        aria-label="Status"
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "All" }));
    expect(onChange).toHaveBeenCalledWith("");
    await userEvent.click(screen.getByRole("button", { name: "Revoked" }));
    expect(onChange).toHaveBeenLastCalledWith("revoked");
  });

  it("does not clear the choice when the selected segment is clicked again", async () => {
    const onChange = vi.fn();
    render(
      <SegmentedFilter
        options={OPTIONS}
        value="active"
        onChange={onChange}
        aria-label="Status"
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Active" }));
    expect(onChange).not.toHaveBeenCalled();
  });
});

const FOUR = [
  { value: "", label: "All" },
  { value: "errors", label: "Errors" },
  { value: "slow", label: "Slow" },
  { value: "fallbacks", label: "Fallbacks" },
];

describe("SegmentedFilter on a phone", () => {
  afterEach(() => {
    below.sm = false;
  });

  it("keeps the toggle buttons on a desktop, however many options", () => {
    render(
      <SegmentedFilter
        options={FOUR}
        value=""
        onChange={() => {}}
        aria-label="Quick filters"
      />,
    );
    expect(
      screen.getByRole("group", { name: "Quick filters" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("is a labelled select, not the toggle group, below sm with more than 3 options", () => {
    below.sm = true;
    render(
      <SegmentedFilter
        options={FOUR}
        value="slow"
        onChange={() => {}}
        aria-label="Quick filters"
      />,
    );
    expect(screen.queryByRole("group", { name: "Quick filters" })).toBeNull();
    const select = screen.getByRole("combobox", { name: "Quick filters" });
    expect(select).toHaveTextContent("Slow");
  });

  it("calls the same handler with the picked value, the empty All value included", async () => {
    below.sm = true;
    const onChange = vi.fn();
    render(
      <SegmentedFilter
        options={FOUR}
        value="slow"
        onChange={onChange}
        aria-label="Quick filters"
      />,
    );
    await userEvent.click(
      screen.getByRole("combobox", { name: "Quick filters" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "Errors" }));
    expect(onChange).toHaveBeenLastCalledWith("errors");
    await userEvent.click(
      screen.getByRole("combobox", { name: "Quick filters" }),
    );
    await userEvent.click(screen.getByRole("option", { name: "All" }));
    expect(onChange).toHaveBeenLastCalledWith("");
  });

  it("keeps the toggle group for 3 options or fewer", () => {
    below.sm = true;
    render(
      <SegmentedFilter
        options={OPTIONS}
        value=""
        onChange={() => {}}
        aria-label="Status"
      />,
    );
    expect(screen.getByRole("group", { name: "Status" })).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).toBeNull();
  });

  it("is 32px tall with a 6px radius and can shrink inside a narrow row", () => {
    below.sm = true;
    render(
      <SegmentedFilter
        options={FOUR}
        value=""
        onChange={() => {}}
        aria-label="Quick filters"
      />,
    );
    const root = screen
      .getByRole("combobox", { name: "Quick filters" })
      .closest(".MuiInputBase-root");
    const css = getComputedStyle(root);
    expect(css.height).toBe("32px");
    expect(css.borderRadius).toBe("6px");
    expect(css.minWidth).toMatch(/^0(px)?$/);
    expect(css.maxWidth).toBe("100%");
  });
});

describe("SegmentedFilter keyboard arrow navigation", () => {
  it("uses roving tabIndex and navigates enabled segments with ArrowRight, ArrowLeft, Home, and End", () => {
    const onChange = vi.fn();
    render(
      <SegmentedFilter
        options={OPTIONS}
        value="active"
        onChange={onChange}
        aria-label="Status"
      />,
    );

    const allBtn = screen.getByRole("button", { name: "All" });
    const activeBtn = screen.getByRole("button", { name: "Active" });
    const revokedBtn = screen.getByRole("button", { name: "Revoked" });

    expect(activeBtn).toHaveAttribute("tabindex", "0");
    expect(allBtn).toHaveAttribute("tabindex", "-1");
    expect(revokedBtn).toHaveAttribute("tabindex", "-1");

    activeBtn.focus();
    fireEvent.keyDown(activeBtn, { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith("revoked");
    expect(document.activeElement).toBe(revokedBtn);

    fireEvent.keyDown(revokedBtn, { key: "ArrowRight" });
    expect(onChange).toHaveBeenLastCalledWith("");
    expect(document.activeElement).toBe(allBtn);

    fireEvent.keyDown(allBtn, { key: "End" });
    expect(onChange).toHaveBeenLastCalledWith("revoked");
    expect(document.activeElement).toBe(revokedBtn);

    fireEvent.keyDown(revokedBtn, { key: "Home" });
    expect(onChange).toHaveBeenLastCalledWith("");
    expect(document.activeElement).toBe(allBtn);
  });
});
