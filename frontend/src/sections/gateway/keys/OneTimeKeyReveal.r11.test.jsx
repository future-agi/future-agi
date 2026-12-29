import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";

it("wraps a long rotated key without sideways scrolling and copies the whole value", async () => {
  const user = userEvent.setup();
  const value = "sample-".repeat(10);
  render(
    <OneTimeKeyReveal
      reveal={{
        name: "Rotate fixture",
        secret: value,
        rotationStatus: { severity: "success", text: "Fixture confirmation" },
      }}
      onDone={vi.fn()}
    />,
  );
  const dialog = within(
    screen.getByRole("dialog", { name: "Copy your new key" }),
  );
  // The key is masked until shown (key-masking change): show it first.
  await user.click(dialog.getByRole("button", { name: "Show key" }));
  const code = dialog.getByText(value);
  const copy = dialog.getByRole("button", { name: "Copy key" });
  expect(code).toHaveStyle({
    overflowWrap: "anywhere",
    whiteSpace: "pre-wrap",
  });
  expect(code).not.toHaveStyle({ overflowX: "auto" });
  expect(code).not.toHaveAttribute("tabindex");
  expect(code).not.toContainElement(copy);
  expect(copy).toBeVisible();
  expect(dialog.getByText(/it will not be shown again/i)).toBeVisible();
  await user.click(copy);
  expect(await navigator.clipboard.readText()).toBe(value);
});

it("gives Copy and Done at least 44 pixels on narrow screens", () => {
  render(
    <OneTimeKeyReveal
      reveal={{
        name: "Rotate fixture",
        secret: "sample-only",
        rotationStatus: { severity: "success", text: "Fixture confirmation" },
      }}
      onDone={vi.fn()}
    />,
  );

  // jsdom does not apply media queries; inspect the style for the xs breakpoint.
  const phoneStyles = Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules))
    .filter((rule) => rule.conditionText === "(min-width:0px)")
    .flatMap((rule) => Array.from(rule.cssRules));
  const phoneSize = (control, dimension) =>
    Math.max(
      0,
      ...phoneStyles
        .filter(
          (rule) => rule.selectorText && control.matches(rule.selectorText),
        )
        .flatMap((rule) => [
          parseFloat(rule.style.getPropertyValue(dimension)) || 0,
          parseFloat(rule.style.getPropertyValue(`min-${dimension}`)) || 0,
        ]),
    );
  const copy = screen.getByRole("button", { name: "Copy key" });
  const done = screen.getByRole("button", { name: "Done" });
  expect(phoneSize(copy, "width")).toBeGreaterThanOrEqual(44);
  expect(phoneSize(copy, "height")).toBeGreaterThanOrEqual(44);
  expect(phoneSize(done, "width")).toBeGreaterThanOrEqual(44);
  expect(phoneSize(done, "height")).toBeGreaterThanOrEqual(44);
});
