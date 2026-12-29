import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import InputOutputSearch from "../InputOutputSearch";

// On a phone (below sm) the Observe search grows to fill its toolbar line
// from a 160px start, so at 360 it can sit beside Trace/Spans instead of
// taking a line of its own. From sm up it takes the room its toolbar has,
// from 120px, where the toolbar still fits beside the tabs, to 240px.
// jsdom has no layout, so this pins the generated rules per media query.

const PHONE = "@media(max-width:599.95px)";

// rulesOf reports the plain and xs (`min-width:0px`) rules as "base".
const searchRules = () => {
  render(<InputOutputSearch value="" onChange={() => {}} />);
  const root = screen
    .getByRole("textbox", { name: "Search input or output" })
    .closest(".MuiTextField-root");
  return { rules: rulesOf(root) };
};

describe("Observe search width on a phone", () => {
  it("grows to fill its line from a 160px start below sm", () => {
    const { rules } = searchRules();
    const phone = rules[PHONE];
    expect(phone).toBeDefined();
    expect(phone["flex-grow"]).toBe("1");
    expect(phone["flex-basis"]).toBe("160px");
    expect(phone["min-width"]).toBe("160px");
    expect(phone["max-width"]).toBe("100%");
    expect(phone.width).toBe("auto");
  });

  it("lets the phone rule win over the width it has elsewhere", () => {
    render(<InputOutputSearch value="" onChange={() => {}} />);
    const css = [...document.querySelectorAll("style")]
      .map((s) => s.textContent)
      .join("\n")
      .replace(/\s+/g, "");
    const root = screen
      .getByRole("textbox", { name: "Search input or output" })
      .closest(".MuiTextField-root");
    const cls = [...root.classList].find((c) => c.startsWith("css-"));
    const elsewhere = css.search(
      new RegExp(`\\.${cls}\\{[^}]*[;{]width:120px`),
    );
    const phone = css.indexOf(`${PHONE}{.${cls}{`);
    expect(elsewhere).toBeGreaterThan(-1);
    // Same specificity, so the later rule decides the width below sm.
    expect(phone).toBeGreaterThan(elsewhere);
  });

  it("takes the room there is from sm up, from 120px to 240px", () => {
    const { rules } = searchRules();
    expect(rules.base["min-width"]).toBe("120px");
    expect(rules.base["max-width"]).toBe("240px");
    expect(rules.base.flex).toBe("1000 1 120px");
  });

  it("shows words that fit beside its icon at its narrowest", () => {
    render(<InputOutputSearch value="" onChange={() => {}} />);
    // "Search input or output" would be cut there. A screen reader still
    // hears it in full.
    const field = screen.getByRole("textbox", {
      name: "Search input or output",
    });
    expect(field).toHaveAttribute("placeholder", "Input or output");
  });
});
