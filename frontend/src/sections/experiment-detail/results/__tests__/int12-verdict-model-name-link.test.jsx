// Step 24: the Matrix ship line links its row, never digits inside a model
// name: in `Don't ship llama-3.1-70b (#4) yet: it fails 3, …` the "3" of
// "llama-3.1-70b" stays plain text and the row reference is the link.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import VerdictFold from "../VerdictFold";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, () => {}],
}));

afterEach(cleanup);

const SENTENCE =
  "Don't ship llama-3.1-70b (#4) yet: it fails 3, 6 and 7 more, which claude-sonnet (#3) passes.";

const shipItem = (verdict, linkText = "3") => ({
  key: "next-step",
  last: true,
  pin: true,
  link: { text: linkText, href: "/dashboard/develop/d1/compare/data" },
  verdict: {
    tone: "worse",
    deltaPts: -Infinity,
    sentence: SENTENCE,
    chips: [],
    confidence: null,
    ...verdict,
  },
  actions: [],
});

const renderFold = (item) =>
  render(<VerdictFold items={[item]} surface="matrix" oneLine testId="fold" />);

describe("int12 verdict link never lands inside a model name", () => {
  it("keeps llama-3.1-70b whole and links the row reference", () => {
    renderFold(shipItem({ parts: [{ t: "text", text: SENTENCE }] }));
    const sentence = screen.getByTestId("verdict-sentence");
    const link = screen.getByTestId("verdict-sentence-link");
    expect(sentence.textContent).toBe(SENTENCE);
    expect(link.textContent).toBe("3");
    // The text before the link ends with the row's lead-in, not "llama-".
    expect(link.previousSibling?.textContent ?? "").not.toMatch(/llama-$/);
    expect(sentence.textContent.indexOf("llama-3.1-70b")).toBeGreaterThan(-1);
    expect(
      [...sentence.childNodes]
        .filter((n) => n.nodeType === 3)
        .map((n) => n.textContent)
        .join("|"),
    ).toMatch(/^Don't ship llama-3\.1-70b \(#4\) yet: it fails \|/);
  });

  it("links the row part when the line names its rows as parts", () => {
    renderFold(
      shipItem(
        {
          sentence:
            "Don't ship llama-3.1-70b (#4) yet: it fails Row 3 and Row 6, which claude-sonnet (#3) passes.",
          parts: [
            { t: "text", text: "Don't ship llama-3.1-70b (#4) yet: it fails " },
            { t: "row", rowRef: 3, rowId: "r3", text: "Row 3" },
            { t: "text", text: " and " },
            { t: "row", rowRef: 6, rowId: "r6", text: "Row 6" },
            { t: "text", text: ", which claude-sonnet (#3) passes." },
          ],
        },
        "Row 3",
      ),
    );
    expect(screen.getByTestId("verdict-sentence-link").textContent).toBe(
      "Row 3",
    );
    expect(screen.getByTestId("verdict-sentence").textContent).toBe(
      "Don't ship llama-3.1-70b (#4) yet: it fails Row 3 and Row 6, which claude-sonnet (#3) passes.",
    );
  });

  it("shows no link when the row label appears only inside a model name", () => {
    renderFold(
      shipItem({
        sentence: "Don't ship llama-3.1-70b (#4) yet.",
        parts: [{ t: "text", text: "Don't ship llama-3.1-70b (#4) yet." }],
      }),
    );
    expect(screen.queryByTestId("verdict-sentence-link")).toBeNull();
  });
});
