import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { PHONE_QUERY } from "src/sections/common/ux/usePhone";
import VerdictFold from "../VerdictFold";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, () => {}],
}));

const matchMedia = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = matchMedia;
});

const beforeRow = "Don't ship llama-3.1-70b (#4) yet: it fails ";
const afterRow = ", which claude-sonnet (#3) passes.";
const sentence = `${beforeRow}Row 3${afterRow}`;
const pin = {
  key: "ship",
  pin: true,
  last: true,
  link: { text: "Row 3", href: "/compare/data?row=r3" },
  verdict: {
    tone: "worse",
    sentence,
    parts: [
      { t: "text", text: beforeRow },
      { t: "row", rowRef: 3, rowId: "r3", text: "Row 3" },
      { t: "text", text: afterRow },
    ],
  },
};

function renderFold(width, head = pin) {
  window.matchMedia = (query) => ({
    matches: query === PHONE_QUERY && width < 640,
    media: query,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
  });
  const other = {
    key: "other",
    verdict: {
      tone: "tie",
      parts: [{ t: "text", text: "The runs have similar results." }],
    },
  };
  render(
    <VerdictFold
      items={[head, other]}
      surface="matrix"
      leadKey={head.key}
      oneLine
      testId="matrix-verdict"
      after={
        <>
          <button type="button">Why?</button>
          <button type="button">Quality details</button>
        </>
      }
    />,
  );
}

it("wraps the complete linked verdict with its actions below at 390 px", () => {
  renderFold(390);
  const fold = screen.getByTestId("matrix-verdict");
  const text = screen.getByTestId("verdict-sentence");
  const link = screen.getByRole("link", { name: "Row 3" });
  const actions = screen.getByRole("button", { name: "Why?" }).parentElement;
  expect(fold).toHaveStyle({ flexDirection: "column", alignItems: "stretch" });
  expect(text).toHaveStyle({ display: "block", overflow: "visible" });
  expect(text).toHaveTextContent(sentence);
  expect(text).toContainElement(link);
  expect(link).toHaveAttribute("href", "/compare/data?row=r3");
  expect(actions).not.toBe(fold);
  expect(actions).toHaveStyle({ flexWrap: "wrap" });
  expect(actions).toContainElement(
    screen.getByRole("button", { name: "Quality details" }),
  );
  expect(actions).toContainElement(
    screen.getByRole("button", { name: "+1 more" }),
  );
});

it("also removes the clamp from an unlinked verdict on a phone", () => {
  renderFold(390, { key: "lead", verdict: pin.verdict });
  expect(screen.getByText(afterRow.trim(), { exact: false })).toHaveStyle({
    display: "block",
    overflow: "visible",
  });
});

it("keeps the inline desktop layout at 1440 px", () => {
  renderFold(1440);
  expect(screen.getByTestId("matrix-verdict")).toHaveStyle({
    flexDirection: "row",
    alignItems: "center",
  });
  expect(screen.getByTestId("verdict-sentence")).toHaveStyle({
    display: "-webkit-box",
    overflow: "hidden",
  });
});
