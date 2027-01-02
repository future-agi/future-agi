import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";

import TextBlock from "../TextBlock";
import { plainFormulas } from "../../helpers/plainFormulas";

const show = (content) => render(<TextBlock content={content} />).container;

describe("a table in an answer", () => {
  const TABLE = [
    "| Measure | Goal | Now |",
    "|---|---|---|",
    "| Groundedness | $\\ge 98%$ | 10 |",
    "| Response time | $< 2.0\\text{ s}$ | 1.4 s |",
  ].join("\n");

  it("keeps words and numbers whole and scrolls sideways", () => {
    show(TABLE);
    for (const text of ["Measure", "Groundedness", "10"])
      expect(screen.getByText(text)).toHaveStyle({
        "word-break": "normal",
        "overflow-wrap": "normal",
      });
    expect(screen.getByRole("table").parentElement).toHaveStyle({
      "overflow-x": "auto",
    });
  });

  it("shows simple formulas as plain text", () => {
    show(TABLE);
    expect(screen.getByText("≥ 98%")).toBeInTheDocument();
    expect(screen.getByText("< 2.0 s")).toBeInTheDocument();
  });
});

describe("a formula in an answer", () => {
  it.each([
    ["Score $\\geq 0.8$ of $1$.", "Score ≥ 0.8 of $1$."],
    [
      "Target $95\\%$ or $\\approx 3 \\times 10^{2}$",
      "Target 95% or ≈ 3 × 10^2",
    ],
    ["Found with $p < 0.05$.", "Found with p < 0.05."],
    ["It took $2\\frac{1}{2}$ hours", "It took 2 1/2 hours"],
    ["It is \\(x \\le 5\\,\\text{ms}\\) now", "It is x ≤ 5 ms now"],
    ["$$\n\\text{Rate} = \\frac{9}{10}\n$$", "Rate = 9/10"],
    ["\\[\n\\text{Rate} = \\frac{a + b}{c}\n\\]", "Rate = (a + b)/c"],
  ])("becomes plain text when it is simple (%#)", (content, text) => {
    expect(show(content)).toHaveTextContent(text, {
      normalizeWhitespace: true,
    });
  });

  it.each([
    ["It costs $5 and then $10 a month.", "It costs $5 and then $10 a month."],
    ["From $5-$10 to US$20 and A$", "From $5-$10 to US$20 and A$"],
    ["Price \\$5 \\ge \\$3", "Price $5 \\ge $3"],
    [
      "It costs $100 with gpt\\_4 or R$ 500 in Brazil",
      "It costs $100 with gpt_4 or R$ 500 in Brazil",
    ],
    ["Take rows\\[0\\] \\(optional\\)", "Take rows[0] (optional)"],
    ["Use `$\\ge 98$` here", "Use $\\ge 98$ here"],
    ["```\n$\\ge 98$\n```", "$\\ge 98$"],
    ["Hard: $\\int_0^1 f$", "Hard: $\\int_0^1 f$"],
  ])("leaves money, code and hard formulas alone (%#)", (content, text) => {
    expect(show(content)).toHaveTextContent(text, {
      normalizeWhitespace: true,
    });
  });

  // ">" at the start of a line is a quotation in markdown.
  it.each([
    ["- $> 0.9$: Excellent\n- $< 0.7$: Poor", "> 0.9: Excellent"],
    ["It passes when the score is\n\n$> 0.8$", "> 0.8"],
    ["Pass rule:\n\n$$\n> 0.8\n$$", "> 0.8"],
    ["1. $\\gt 90\\%$ of the rows pass", "> 90% of the rows pass"],
  ])("keeps a sign at the start of a line (%#)", (content, text) => {
    const container = show(content);
    expect(container).toHaveTextContent(text);
    expect(container.querySelector("blockquote")).toBeNull();
  });

  it("is quick with a long hostile text", () => {
    const start = performance.now();
    for (const part of ["$", "$a", "\\(", "\\[x", "`", "$\\", "$\\{^{", "```$"])
      plainFormulas(part.repeat(100000 / part.length));
    expect(performance.now() - start).toBeLessThan(2000);
  });
});
