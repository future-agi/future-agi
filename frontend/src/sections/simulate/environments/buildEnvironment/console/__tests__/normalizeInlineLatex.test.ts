import { describe, it, expect } from "vitest";
import { normalizeInlineLatex } from "../normalizeInlineLatex";

describe("normalizeInlineLatex", () => {
  it("converts the reported right-rail builder chat arrow sequence", () => {
    const input =
      "lookup_account $\\rightarrow$ verify_account_holder $\\rightarrow$ log_compliance_event $\\rightarrow$ escalate_ticket (#1)";
    expect(normalizeInlineLatex(input)).toBe(
      "lookup_account → verify_account_holder → log_compliance_event → escalate_ticket (#1)",
    );
  });

  it("converts common inline LaTeX arrows, comparisons, and operators", () => {
    expect(
      normalizeInlineLatex(
        "Arrows: $\\to$ $\\leftarrow$ $\\leftrightarrow$ $\\Rightarrow$ $\\Leftarrow$ $\\Leftrightarrow$ $\\implies$ $\\iff$",
      ),
    ).toBe("Arrows: → ← ↔ ⇒ ⇐ ⇔ ⇒ ⇔");

    expect(
      normalizeInlineLatex(
        "Math: $x \\ge 10$, $y \\geq 5$, $a \\le 3$, $b \\leq 2$, $c \\neq 0$, $3 \\times 4$, $\\approx 95\\%$, $\\pm 2$",
      ),
    ).toBe("Math: x ≥ 10, y ≥ 5, a ≤ 3, b ≤ 2, c ≠ 0, 3 × 4, ≈ 95%, ± 2");
  });

  it("converts \\(...\\) and $$...$$ delimited expressions", () => {
    expect(normalizeInlineLatex("Step A \\(\\rightarrow\\) Step B")).toBe(
      "Step A → Step B",
    );
    expect(normalizeInlineLatex("Threshold \\(score \\ge 0.8\\)")).toBe(
      "Threshold score ≥ 0.8",
    );
    expect(normalizeInlineLatex("Display $$a \\neq b$$")).toBe(
      "Display a ≠ b",
    );
  });

  it("unwraps \\text{} and escaped punctuation inside math spans", () => {
    expect(
      normalizeInlineLatex("$\\text{pass\\_rate} \\ge 95\\%$"),
    ).toBe("pass_rate ≥ 95%");
  });

  it("preserves adjacent math spans like $\\rightarrow$$\\leftarrow$", () => {
    expect(normalizeInlineLatex("$\\rightarrow$$\\leftarrow$")).toBe("→←");
  });

  it("never mangles currency amounts or mixes them with nearby inline LaTeX", () => {
    expect(normalizeInlineLatex("Upgrade from $100 to $200 per month")).toBe(
      "Upgrade from $100 to $200 per month",
    );
    expect(normalizeInlineLatex("Cost moved $100 $\\rightarrow$ $200")).toBe(
      "Cost moved $100 → $200",
    );
    expect(
      normalizeInlineLatex("Range $10 to $20 ($\\pm$ $2 buffer)"),
    ).toBe("Range $10 to $20 (± $2 buffer)");
    // Unclosed dollar before a currency amount must not swallow `$200`
    expect(normalizeInlineLatex("Compare $100 \\rightarrow $200")).toBe(
      "Compare $100 \\rightarrow $200",
    );
  });

  it("never mangles shell variables or escaped dollars", () => {
    expect(normalizeInlineLatex("Run with $HOME and $PATH in $SHELL")).toBe(
      "Run with $HOME and $PATH in $SHELL",
    );
    expect(normalizeInlineLatex("Literal \\$\\rightarrow\\$ stays raw")).toBe(
      "Literal \\$\\rightarrow\\$ stays raw",
    );
    expect(normalizeInlineLatex("Bare \\rightarrow outside math stays raw")).toBe(
      "Bare \\rightarrow outside math stays raw",
    );
  });

  it("never modifies inline code spans or fenced code blocks", () => {
    expect(
      normalizeInlineLatex(
        "Use `$\\rightarrow$` inline and `` `$\\ge$` `` in double ticks, while $\\rightarrow$ converts.",
      ),
    ).toBe(
      "Use `$\\rightarrow$` inline and `` `$\\ge$` `` in double ticks, while → converts.",
    );

    const fenced = [
      "Before $\\rightarrow$ code:",
      "```tex",
      "a $\\rightarrow$ b",
      "\\(x \\ge 1\\)",
      "```",
      "~~~",
      "c $\\neq$ d",
      "~~~",
      "After $\\leftarrow$ code.",
    ].join("\n");

    expect(normalizeInlineLatex(fenced)).toBe(
      [
        "Before → code:",
        "```tex",
        "a $\\rightarrow$ b",
        "\\(x \\ge 1\\)",
        "```",
        "~~~",
        "c $\\neq$ d",
        "~~~",
        "After ← code.",
      ].join("\n"),
    );
  });

  it("leaves unsupported complex LaTeX commands intact", () => {
    expect(normalizeInlineLatex("Formula $\\frac{1}{2}$ stays intact")).toBe(
      "Formula $\\frac{1}{2}$ stays intact",
    );
  });
});
