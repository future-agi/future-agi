// At 390 px the compare Matrix run header gives the role chip the whole
// column width (it sits under the run chip and pick box, not beside them),
// and the chip's words wrap instead of being cut to `Baseli…` / `Candi…`.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { MatrixColumnHeader } from "../MatrixHeader";

const run = (id, label, name) => ({ run_id: id, id, label, name });
const stats = (over = {}) => ({
  label: "#3",
  name: "claude-sonnet",
  k: 1,
  attempts: 20,
  passAt1: { rate: 0.9, pass: 18, n: 20 },
  passAt1Text: "90.0% (18/20)",
  costPerRow: 0.0012,
  costText: "$0.0012",
  p50: 914.4,
  p50Text: "914 ms",
  better: 1,
  worse: 9,
  ...over,
});
const color = { solid: "#7B5CF5", soft: "#EEE9FE" };

beforeEach(() => {
  window.matchMedia.mockImplementation((query) => ({
    matches: /max-width:\s*599\.95px/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
});
afterEach(cleanup);

// jsdom does not compute grid placement, so read the emotion rules that
// apply to an element (more specific rules win, then later ones).
function rulesFor(el) {
  const hits = [];
  for (const sheet of Array.from(document.styleSheets)) {
    for (const rule of Array.from(sheet.cssRules ?? [])) {
      if (!rule.selectorText || !rule.style) continue;
      let hit = false;
      try {
        hit = el.matches(rule.selectorText);
      } catch {
        hit = false;
      }
      if (hit) hits.push(rule);
    }
  }
  const weight = (rule) => (rule.selectorText.match(/[.#[:]/g) ?? []).length;
  const out = {};
  hits
    .map((rule, i) => ({ rule, i }))
    .sort((a, b) => weight(a.rule) - weight(b.rule) || a.i - b.i)
    .forEach(({ rule }) => {
      for (let i = 0; i < rule.style.length; i += 1) {
        const prop = rule.style[i];
        out[prop] = rule.style.getPropertyValue(prop).replace(/\s+/g, "");
      }
    });
  return out;
}

function renderHead(props) {
  render(
    <MatrixColumnHeader
      color={color}
      baselineLabel="#3"
      onPick={() => {}}
      onRemove={() => {}}
      {...props}
    />,
  );
}

describe("compare Matrix run header at 390 px: role chip", () => {
  it.each([
    [
      "Baseline",
      {
        run: run("r3", "#3", "claude-sonnet"),
        stats: stats(),
        isBaseline: true,
      },
    ],
    [
      "Candidate",
      {
        run: run("r4", "#4", "llama-3.1-70b"),
        stats: stats({ label: "#4" }),
        roleText: "New",
      },
    ],
  ])(
    "shows the whole word %s across the full column, never cut short",
    async (word, props) => {
      renderHead(props);
      const head = await screen.findByTestId("matrix-run-head-phone");
      const main = within(head).getByTestId("matrix-run-head-main");
      const pick = within(head).getByTestId("matrix-run-head-pick");
      // The role chip's block spans both grid columns, below the pick box row.
      expect(rulesFor(main)["grid-column"]).toBe("1/-1");
      expect(rulesFor(pick)["grid-row"]).toBe("1");
      expect(rulesFor(main)["grid-row"]).toBe("2");
      const chip = within(main).getByTestId("matrix-role-chip");
      expect(chip).toHaveTextContent(new RegExp(`^${word}$`));
      // The label wraps rather than ellipsizing.
      const label = chip.querySelector(".MuiChip-label");
      const labelCss = rulesFor(label);
      expect(labelCss["text-overflow"]).not.toBe("ellipsis");
      expect(labelCss["white-space"]).toBe("normal");
    },
  );
});
