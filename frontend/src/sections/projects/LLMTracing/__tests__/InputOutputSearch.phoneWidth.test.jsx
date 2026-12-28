import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import InputOutputSearch from "../InputOutputSearch";

// On a phone (below sm) the Observe search grows to fill its toolbar line
// from a 160px start, so at 360 it can sit beside Trace/Spans instead of
// taking a line of its own at a fixed 240. From sm up it keeps its widths:
// 240, 140 from md, 240 from lg, never growing.
// jsdom has no layout, so this pins the generated rules per media query.

const PHONE = "@media(max-width:599.95px)";
const XS_UP = "@media(min-width:0px)";
const SM_UP = "@media(min-width:600px)";
const MD_UP = "@media(min-width:900px)";
const LG_UP = "@media(min-width:1200px)";

// rulesOf reports the plain and xs (`min-width:0px`) rules as "base".
const searchRules = () => {
  render(<InputOutputSearch value="" onChange={() => {}} />);
  const root = screen
    .getByRole("textbox", { name: "Search input or output" })
    .closest(".MuiTextField-root");
  return { root, rules: rulesOf(root) };
};

describe("Observe search width on a phone", () => {
  it("grows to fill its line from a 160px start below sm", () => {
    const { rules } = searchRules();
    const phone = rules[PHONE];
    expect(phone).toBeDefined();
    expect(phone["flex-grow"]).toBe("1");
    expect(phone["flex-basis"]).toBe("160px");
    expect(phone["min-width"]).toBe("160px");
    expect(phone.width).toBe("auto");
  });

  it("lets the phone rule win over the 240px width", () => {
    render(<InputOutputSearch value="" onChange={() => {}} />);
    const css = [...document.querySelectorAll("style")]
      .map((s) => s.textContent)
      .join("\n")
      .replace(/\s+/g, "");
    const root = screen
      .getByRole("textbox", { name: "Search input or output" })
      .closest(".MuiTextField-root");
    const cls = [...root.classList].find((c) => c.startsWith("css-"));
    const xs = css.indexOf(`${XS_UP}{.${cls}{width:240px`);
    const phone = css.indexOf(`${PHONE}{.${cls}{`);
    expect(phone).toBeGreaterThan(-1);
    // Same specificity, so the later rule decides the width below sm.
    expect(phone).toBeGreaterThan(xs);
  });

  it("keeps the sm-and-up widths: 240, 140 from md, 240 from lg, never growing", () => {
    const { root, rules } = searchRules();
    expect(rules.base.width).toBe("240px");
    expect(rules.base["min-width"]).toBe("140px");
    expect(rules.base["max-width"]).toBe("100%");
    expect(rules.base["flex-shrink"]).toBe("1");
    expect(rules.base["flex-grow"]).toBeUndefined();
    expect(rules.base["flex-basis"]).toBeUndefined();
    expect(rules[SM_UP]).toBeUndefined();
    expect(rules[MD_UP]?.width).toBe("140px");
    expect(rules[LG_UP]?.width).toBe("240px");
    const style = getComputedStyle(root);
    expect(style.minWidth).toBe("140px");
    expect(style.flexShrink).toBe("1");
  });

  it("shows words that fit beside its icon at 140px", () => {
    render(<InputOutputSearch value="" onChange={() => {}} />);
    // Measured in the browser: 88px are left, and "Search input or output"
    // takes 120px. A screen reader still hears it in full.
    const field = screen.getByRole("textbox", {
      name: "Search input or output",
    });
    expect(field).toHaveAttribute("placeholder", "Input or output");
  });
});
