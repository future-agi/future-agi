import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cssPx, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/components/svg-color", () => ({ default: () => null }));

const { default: DuplicateAlert } = await import(
  "../components/DuplicateALert"
);

afterEach(cleanup);

describe("duplicate alert dialog on a phone", () => {
  it("fits a 390 px phone with its actions in view and keeps 560 px on desktop", () => {
    render(
      <DuplicateAlert
        open
        onClose={() => {}}
        onAction={() => {}}
        isLoading={false}
      />,
    );
    expect(screen.getByText("Duplicate alert")).toBeInTheDocument();
    const rules = rulesOf(document.querySelector(".MuiDialog-paper"));
    // The dialog keeps a 16px margin on each side, so a card wider than the
    // screen less 32px pushes its right edge, with the close icon and the
    // Duplicate button, off the screen.
    expect(cssPx(rules.base["min-width"], 390)).toBeLessThanOrEqual(390 - 32);
    expect(cssPx(rules.base["min-width"], 1440)).toBe(560);
    expect(cssPx(rules.base["max-width"], 1440)).toBe(560);
  });

  it("has one close button", () => {
    render(
      <DuplicateAlert
        open
        onClose={() => {}}
        onAction={() => {}}
        isLoading={false}
      />,
    );
    expect(
      screen
        .getAllByRole("button")
        .map((b) => b.getAttribute("aria-label") || b.textContent),
    ).toEqual(["Close", "Cancel", "Duplicate"]);
  });
});
