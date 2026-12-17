import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, cssPx, rulesOf } from "src/utils/__tests__/styleRules";

const SM_UP = "@media(min-width:600px)";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../../states", () => ({
  useExecuteCodeStore: () => ({
    openExecuteCode: true,
    setOpenExecuteCode: () => {},
  }),
}));

const { default: ExecuteCode } = await import("../ExecuteCode/ExecuteCode");

afterEach(cleanup);

// The emotion declarations the drawer's root sets on its paper
// (`.<root class> .MuiDrawer-paper`), by media query ("base" covers xs).
function paperRulesFromRoot(root) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const out = {};
  [...(root?.classList ?? [])]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const re = new RegExp(
        `(@media[^{]*\\{)?\\.${cls} \\.MuiDrawer-paper\\{([^}]*)\\}`,
        "g",
      );
      for (const m of css.matchAll(re)) {
        let media = m[1] ? m[1].slice(0, -1).replace(/\s+/g, "") : "base";
        if (media === "@media(min-width:0px)") media = "base";
        out[media] = out[media] ?? {};
        m[2].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0)
            out[media][decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
        });
      }
    });
  return out;
}

describe("code column drawer width on a phone", () => {
  // The right-anchored paper sizes to its panel plus its 1px left border
  // (border-box). A 390px panel on a 390px phone made the paper 391px wide,
  // starting at x=-1.
  it("is no wider than a 390 px phone, starts at its left edge and is unchanged from sm up", () => {
    render(<ExecuteCode />);
    const paper = document.querySelector(".MuiDrawer-paper");
    const rules = paperRulesFromRoot(paper.closest(".MuiDrawer-root"));
    const panel = rulesOf(
      paper.querySelector("[data-testid='execute-code-disabled']"),
    );

    const viewport = 390;
    const content = cssPx(panel.base.width, viewport);
    // MUI's docked paper has a 1px left border unless the drawer drops it.
    const border = parseFloat(rules.base?.["border-left-width"] ?? "1");
    const max = cssPx(rules.base?.["max-width"] ?? `${Infinity}px`, viewport);
    const paperWidth = Math.min(content + border, max);
    expect(viewport - paperWidth).toBeGreaterThanOrEqual(0);
    expect(content + border).toBeLessThanOrEqual(paperWidth);

    // From sm up: no max width and the 1px border, as before.
    expect(rules[SM_UP]?.["max-width"]).toBe("none");
    expect(rules[SM_UP]?.["border-left-width"]).toBe("1px");
    expect(rules[MD_UP]).toBeUndefined();
  });
});
