import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, cssPx, rulesOf } from "src/utils/__tests__/styleRules";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../states", () => ({
  useExecuteCodeStore: () => ({
    openExecuteCode: true,
    setOpenExecuteCode: () => {},
  }),
}));

const { default: ExecuteCode } = await import("../ExecuteCode/ExecuteCode");

afterEach(cleanup);

describe("code column drawer on a phone", () => {
  // It opens docked (persistent), in the page rather than in a modal layer,
  // so its own layer must clear the 48px top bar (theme appBar, 1100).
  it("opens above the app top bar below md and keeps its layer from md up", () => {
    render(<ExecuteCode />);
    const rules = rulesOf(document.querySelector(".MuiDrawer-paper"));
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("2");
  });

  it("fits a 390 px phone with its title in view and keeps 550 px from md up", () => {
    render(<ExecuteCode />);
    // The right-anchored paper is as wide as the panel; wider than the
    // screen pushes its left edge, with the title, off the screen.
    const paper = document.querySelector(".MuiDrawer-paper");
    expect(paper).toHaveTextContent("Custom Python code");
    const panel = rulesOf(
      paper.querySelector("[data-testid='execute-code-disabled']"),
    );
    const width = panel[MD_UP]?.width ?? panel.base.width;
    expect(cssPx(panel.base.width, 390)).toBeLessThanOrEqual(390);
    expect(cssPx(width, 900)).toBe(550);
    expect(cssPx(width, 1440)).toBe(550);
    expect(cssPx(rulesOf(paper).base["max-width"], 390)).toBeLessThanOrEqual(390);
  });
});
