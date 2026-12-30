import React, { useState } from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { Select } from "../parts";

const OPTIONS = [
  { value: "us", label: "US (Ohio)" },
  { value: "eu", label: "EU (Frankfurt)" },
];

function InCard() {
  const [value, setValue] = useState("us");
  return (
    // Mirrors the auth card: a blurred, transformed box. Either property makes
    // the box the reference for position: fixed children, which shifted the
    // menu away from its field when it rendered inside the card.
    <section
      data-testid="card"
      style={{ backdropFilter: "blur(14px)", transform: "translateY(6px)" }}
    >
      <Select
        label="Data region"
        value={value}
        options={OPTIONS}
        onChange={setValue}
      />
    </section>
  );
}

describe("Signal Select menu", () => {
  it("renders the open menu on document.body, outside the card", () => {
    render(<InCard />);
    fireEvent.mouseDown(screen.getByRole("combobox"));
    const menu = screen.getByRole("listbox");
    expect(screen.getByTestId("card").contains(menu)).toBe(false);
    expect(menu.parentElement.parentElement).toBe(document.body);
    // The wrapper carries the design tokens the menu's styles read.
    expect(menu.parentElement.className).toBe("sg-layer");
  });

  it("picks an option from the menu and closes it", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    fireEvent.mouseDown(trigger);
    const option = screen.getByRole("option", { name: "EU (Frankfurt)" });
    // A press inside the menu must not count as a click outside the field.
    fireEvent.mouseDown(option);
    fireEvent.click(option);
    expect(screen.queryByRole("listbox")).toBeNull();
    expect(trigger).toHaveTextContent("EU (Frankfurt)");
  });

  it("opens and closes from the keyboard", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    fireEvent.click(trigger, { detail: 0 });
    expect(screen.getByRole("listbox")).toBeInTheDocument();
    fireEvent.click(trigger, { detail: 0 });
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("closes on a press outside the field and the menu", () => {
    render(<InCard />);
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("closes on Tab and points the trigger at the highlighted option", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    fireEvent.mouseDown(trigger);
    fireEvent.keyDown(trigger, { key: "ArrowDown" });
    const menu = screen.getByRole("listbox");
    expect(trigger).toHaveAttribute("aria-controls", menu.id);
    const active = document.getElementById(
      trigger.getAttribute("aria-activedescendant"),
    );
    expect(active).toHaveTextContent("EU (Frankfurt)");
    fireEvent.keyDown(trigger, { key: "Tab" });
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("stays open and follows its field when the page scrolls", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    trigger.getBoundingClientRect = () => ({
      top: 100,
      bottom: 136,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    fireEvent.mouseDown(trigger);
    expect(screen.getByRole("listbox").style.top).toBe("140px");
    // The browser (or the user) scrolls the page: the field moves up 40px.
    trigger.getBoundingClientRect = () => ({
      top: 60,
      bottom: 96,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    fireEvent.scroll(document);
    expect(screen.getByRole("listbox").style.top).toBe("100px");
  });

  it("keeps the open menu positioned after a window resize", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    trigger.getBoundingClientRect = () => ({
      top: 100,
      bottom: 136,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    fireEvent.mouseDown(trigger);
    const menu = screen.getByRole("listbox");
    expect(menu.style.top).toBe("140px");

    trigger.getBoundingClientRect = () => ({
      top: 160,
      bottom: 196,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    expect(() => {
      act(() => window.dispatchEvent(new Event("resize")));
    }).not.toThrow();
    expect(screen.getByRole("listbox")).toBe(menu);
    expect(menu.style.top).toBe("200px");
  });

  it("repositions for window scroll and ignores menu scroll", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    trigger.getBoundingClientRect = () => ({
      top: 100,
      bottom: 136,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    fireEvent.mouseDown(trigger);
    const menu = screen.getByRole("listbox");
    expect(menu.style.top).toBe("140px");

    trigger.getBoundingClientRect = () => ({
      top: 60,
      bottom: 96,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    expect(() => {
      act(() => window.dispatchEvent(new Event("scroll")));
    }).not.toThrow();
    expect(screen.getByRole("listbox")).toBe(menu);
    expect(menu.style.top).toBe("100px");

    trigger.getBoundingClientRect = () => ({
      top: 20,
      bottom: 56,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    expect(() => {
      act(() => menu.dispatchEvent(new Event("scroll")));
    }).not.toThrow();
    expect(screen.getByRole("listbox")).toBe(menu);
    expect(menu.style.top).toBe("100px");
  });

  it("closes once its field has scrolled off screen", () => {
    render(<InCard />);
    const trigger = screen.getByRole("combobox");
    trigger.getBoundingClientRect = () => ({
      top: 100,
      bottom: 136,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    fireEvent.mouseDown(trigger);
    trigger.getBoundingClientRect = () => ({
      top: -80,
      bottom: -44,
      left: 20,
      right: 360,
      width: 340,
      height: 36,
    });
    fireEvent.scroll(document);
    expect(screen.queryByRole("listbox")).toBeNull();
  });
});
