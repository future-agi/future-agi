import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import CustomTooltip from "src/components/tooltip/CustomTooltip";

import EvalsTabView from "../EvalsTabView";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip/CustomTooltip", async (importOriginal) => {
  const { default: Tooltip } = await importOriginal();
  return { default: vi.fn(Tooltip) };
});

const explanation = "The reply includes the **synthetic reference**.";
const originalClipboard = Object.getOwnPropertyDescriptor(
  navigator,
  "clipboard",
);

function openExplanation() {
  render(
    <EvalsTabView
      evals={[{ id: "review", eval_name: "Reply check", explanation }]}
    />,
  );
  fireEvent.click(screen.getByTestId("evals-col-name-review"));
  return screen.getByRole("button", { name: "Copy explanation" });
}

afterEach(() => {
  if (originalClipboard)
    Object.defineProperty(navigator, "clipboard", originalClipboard);
  else delete navigator.clipboard;
  vi.useRealTimers();
  CustomTooltip.mockClear();
});

it("shows and announces Copied beside the icon for 1500 ms", async () => {
  vi.useFakeTimers();
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
  const copy = openExplanation();
  const status = copy.querySelector('[aria-live="polite"]');
  expect(status).toBeEmptyDOMElement();

  await act(async () => {
    fireEvent.click(copy);
  });

  expect(writeText).toHaveBeenCalledWith(explanation);
  const label = within(copy).getByText("Copied");
  expect(label).toBeVisible();
  expect(label).toBe(status);
  expect.soft(rulesOf(label).base?.position).not.toBe("absolute");
  expect.soft(rulesOf(label).base?.clip).toBeUndefined();
  expect(screen.getByText("synthetic reference")).toBeVisible();

  act(() => vi.advanceTimersByTime(1499));
  expect(label).toHaveTextContent("Copied");
  act(() => vi.advanceTimersByTime(1));
  expect(status).toBeEmptyDOMElement();
});

it("places the Copy explanation tooltip beside the control instead of above the row", () => {
  openExplanation();

  const [copyProps] =
    CustomTooltip.mock.calls.find(
      ([props]) => props.title === "Copy explanation",
    ) ?? [];
  expect(copyProps).toMatchObject({ show: true, placement: "left" });
});
