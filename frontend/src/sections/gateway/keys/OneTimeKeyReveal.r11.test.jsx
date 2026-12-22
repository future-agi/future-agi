import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";

it("wraps a long key without sideways scrolling and copies the whole value", async () => {
  const user = userEvent.setup();
  const value = "sample-".repeat(10);
  render(
    <OneTimeKeyReveal
      reveal={{
        name: "Key fixture",
        secret: value,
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
