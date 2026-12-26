import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ExpectedCard from "../ExpectedCard";

const NO_EXAMPLE =
  "This row has no example, so there is nothing expected to show.";
const LONG_TOKEN = "reference".repeat(60);
const VIEWPORT_CAP = "min(420px, calc(100vw - 16px))";

function openCard(props) {
  render(<ExpectedCard {...props} />);
  const trigger = screen.getByRole("button", { name: /^Expected:/ });
  vi.spyOn(trigger, "getBoundingClientRect").mockReturnValue(
    new DOMRect(100, 50, 80, 20),
  );
  fireEvent.click(trigger);
  const paper = document.getElementById(
    trigger.getAttribute("aria-describedby"),
  );
  expect(paper).toHaveAttribute("role", "tooltip");
  return paper;
}

// jsdom does not evaluate media queries. Read the Stack's generated rules at
// the requested width, in source order, to account for the sm override.
function minWidthAt(node, width) {
  const selectors = new Set([...node.classList].map((name) => `.${name}`));
  let value = "";
  function visit(rules) {
    for (const rule of rules) {
      if (rule.media) {
        const min = rule.media.mediaText.match(/^\(min-width:\s*(\d+)px\)$/);
        if (min && width >= Number(min[1])) visit(rule.cssRules);
      } else if (selectors.has(rule.selectorText)) {
        value = rule.style.getPropertyValue("min-width") || value;
      }
    }
  }
  for (const sheet of document.styleSheets) visit(sheet.cssRules);
  return value;
}

afterEach(() => vi.restoreAllMocks());

it.each([360, 390])("fits the opened no-example card at %i px", (width) => {
  const paper = openCard({ noExample: true });
  const message = within(paper).getByText(NO_EXAMPLE);

  expect.soft(getComputedStyle(paper).maxWidth).toBe(VIEWPORT_CAP);
  expect.soft(getComputedStyle(paper).boxSizing).toBe("border-box");
  expect(minWidthAt(message.parentElement, width)).toMatch(/^0(px)?$/);
});

it.each([360, 390])(
  "lets normal Expected text shrink and wrap at %i px",
  (width) => {
    const paper = openCard({ row: { expected_summary: LONG_TOKEN } });
    const summary = within(paper).getByText(LONG_TOKEN);

    expect.soft(minWidthAt(summary.parentElement, width)).toMatch(/^0(px)?$/);
    expect(getComputedStyle(summary).overflowWrap).toBe("anywhere");
  },
);

it("keeps the normal row's desktop sizing from sm up", () => {
  const paper = openCard({ row: { expected_summary: LONG_TOKEN } });
  const body = within(paper).getByText(LONG_TOKEN).parentElement;

  expect(minWidthAt(body, 600)).toBe("300px");
  expect(minWidthAt(body, 1440)).toBe("300px");
  // At desktop width the viewport term is larger than the 420 px ceiling.
  expect(["420px", VIEWPORT_CAP]).toContain(getComputedStyle(paper).maxWidth);
});

it("sizes the Expected trigger for touch only on phones", () => {
  const { unmount } = render(<ExpectedCard noExample phone />);
  const phone = getComputedStyle(
    screen.getByRole("button", { name: /^Expected:/ }),
  );
  expect(phone.minHeight).toBe("44px");
  expect(phone.minWidth).toBe("44px");
  unmount();
  render(<ExpectedCard noExample />);
  const desktop = getComputedStyle(
    screen.getByRole("button", { name: /^Expected:/ }),
  );
  expect(desktop.minHeight).not.toBe("44px");
  expect(desktop.minWidth).not.toBe("44px");
});
