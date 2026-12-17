import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import DataToolbarRow from "../DataToolbarRow";

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const mount = () =>
  render(
    <DataToolbarRow>
      <div>left half</div>
      <div data-action-bar="grid">actions</div>
    </DataToolbarRow>,
  );

describe("dataset toolbar row by width", () => {
  it.each([390, 639])(
    "at %i px the row wraps and the action bar never exceeds the row",
    (width) => {
      installViewport(width);
      mount();
      const row = screen.getByText("left half").parentElement;
      expect(getComputedStyle(row).flexWrap).toBe("wrap");
      expect(getComputedStyle(screen.getByText("actions")).maxWidth).toBe(
        "100%",
      );
    },
  );
  it("at 1024 px the row stays one line", () => {
    installViewport(1024);
    mount();
    const row = screen.getByText("left half").parentElement;
    expect(getComputedStyle(row).flexWrap).toBe("nowrap");
  });
});
