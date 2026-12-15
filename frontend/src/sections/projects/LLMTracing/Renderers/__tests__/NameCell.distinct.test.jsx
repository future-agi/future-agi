import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import NameCell from "../NameCell";

const ROOT = "walk4-root-agent-run-mx057otr";
const ANSWER = "walk4-child-llm-answer-mx057otr";
const REVIEW = "walk4-child-llm-review-mx057otr";
const SEED_NAMES = [ROOT, ANSWER, REVIEW];
const LONG_A = `walk4-${"a".repeat(44)}-mx057otr1`;
const LONG_B = `walk4-${"b".repeat(44)}-mx057otr1`;
const MIDDLE_A = "walk4-aaaaaaaaaa…aaaaa-mx057otr1";

const renderName = (name, width, pageNames) => {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: query === "(max-width:599.95px)" && width < 600,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  render(
    <div role="row">
      <div role="gridcell">
        <NameCell value={name} pageNames={pageNames} />
      </div>
    </div>,
  );
  return screen.getByRole("gridcell", { name });
};

afterEach(() => vi.unstubAllGlobals());

it.each([
  ["root seed", ROOT, SEED_NAMES, ROOT],
  ["answer seed", ANSWER, SEED_NAMES, ANSWER],
  ["review seed", REVIEW, SEED_NAMES, REVIEW],
  ["short name", "ChatOpenAI", ["ChatOpenAI", "x"], "ChatOpenAI"],
  ["long answer", LONG_A, [LONG_A, LONG_B], "…aaaaaaaaaaaaaaa…aaaaa-mx057otr1"],
  ["long review", LONG_B, [LONG_A, LONG_B], "…bbbbbbbbbbbbbbb…bbbbb-mx057otr1"],
  ["absent page names", LONG_A, undefined, MIDDLE_A],
  ["only identical or empty peers", LONG_A, [LONG_A, LONG_A, ""], MIDDLE_A],
  [
    "name is a prefix of a peer",
    "walk4-agent-step-superlong-planner-call",
    ["walk4-agent-step-superlong-planner-call-retry"],
    "…call",
  ],
  [
    "difference deep in a segment",
    "walk4-abcdefghijklmnopXYZ-tail-extended",
    ["walk4-abcdefghijklmnopQRS-tail-extended"],
    "…XYZ-tail-extended",
  ],
  [
    "segment longer than the budget",
    "walk4-supercalifragilisticexpialidocious-x",
    ["walk4-superman-x"],
    "…supercalifragil…xpialidocious-x",
  ],
  ["32 Unicode code points", "🚀".repeat(32), [], "🚀".repeat(32)],
  [
    "33 Unicode code points",
    "🚀".repeat(33),
    [],
    `${"🚀".repeat(16)}…${"🚀".repeat(15)}`,
  ],
])("shows the phone label for %s", (_case, name, pageNames, expected) => {
  const cell = renderName(name, 390, pageNames);
  const label = cell.querySelector('span[aria-hidden="true"]');
  expect(label).toHaveTextContent(expected);
  expect(label.textContent).toBe(expected);
});

it("keeps the full phone name available to assistive technology and mouse users", () => {
  const cell = renderName(LONG_A, 390, [LONG_B]);
  const label = cell.querySelector('span[aria-hidden="true"]');
  const fullName = label?.nextElementSibling;
  expect(label).toHaveAttribute("title", LONG_A);
  expect(fullName?.tagName).toBe("SPAN");
  expect(fullName).not.toHaveAttribute("aria-hidden");
  expect(fullName).toHaveTextContent(LONG_A);
  expect(rulesOf(fullName).base).toMatchObject({
    position: "absolute",
    overflow: "hidden",
    width: "1px",
    height: "1px",
  });
});

it("emits the phone two-line clamp and the reduced end padding", () => {
  const cell = renderName(ANSWER, 390, SEED_NAMES);
  const label = cell.querySelector('span[aria-hidden="true"]');
  expect(rulesOf(label).base).toMatchObject({
    display: "-webkit-box",
    "-webkit-box-orient": "vertical",
    "-webkit-line-clamp": "2",
    "overflow-wrap": "anywhere",
    "white-space": "normal",
    overflow: "hidden",
  });
  expect(rulesOf(label.parentElement).base["padding-right"]).toBe("0.375rem");
});

it("keeps the desktop DOM text, one-line ellipsis and funnel reserve", () => {
  const cell = renderName(LONG_A, 600, [LONG_B]);
  const label = screen.getByText(LONG_A, { exact: true });
  expect(cell.textContent).toBe(LONG_A);
  expect(label).toHaveAttribute("title", LONG_A);
  expect(label).not.toHaveAttribute("aria-hidden");
  expect(rulesOf(label).base).toMatchObject({
    display: "block",
    "text-overflow": "ellipsis",
    "white-space": "nowrap",
    overflow: "hidden",
  });
  expect(rulesOf(label.parentElement).base["padding-right"]).toBe("40px");
});
