import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/utils", () => ({ copyToClipboard: vi.fn() }));

import { MarkdownBody } from "../SafeMarkdown";
import { hasSimpleHtml, withoutSimpleHtml } from "../markdownModel";

const theme = createTheme({ palette: palette("light"), typography });
const draw = (text, size = "reading") =>
  render(
    <ThemeProvider theme={theme}>
      <MarkdownBody size={size} text={text} />
    </ThemeProvider>,
  ).container;

describe("the simple HTML of a whole message", () => {
  it("is formatted: line breaks, bold and slanted words", () => {
    const page = draw("One<br>two<br/>three, <b>bold</b> and <i>slanted</i>.");
    expect(page.querySelectorAll("br")).toHaveLength(2);
    expect(page.querySelector("b").textContent).toBe("bold");
    expect(page.querySelector("i").textContent).toBe("slanted");
    expect(page.textContent).not.toContain("<");
  });

  it("is formatted: tables, and lines in the cells of a Markdown one", () => {
    const page = draw(
      "Fees:\n\n<table>\n<tr><th>Shop</th><th>Fee</th></tr>\n<tr><td>North</td><td>2.9%</td></tr>\n</table>\n\n| a | b |\n| - | - |\n| one<br>two | 3 |",
    );
    expect(page.querySelectorAll(".md-table table")).toHaveLength(2);
    expect(page.querySelectorAll("tr")).toHaveLength(4);
    expect(page.querySelector("td").textContent).toBe("North");
    expect(page.querySelectorAll("td br")).toHaveLength(1);
  });

  it("keeps no attribute that does something, and no style", () => {
    const page = draw(
      '<table onclick="go()" style="position:fixed"><tr><td onmouseover="go()" id="root">x</td></tr></table>\n\n<b onclick="go()">y</b>',
    );
    expect(page.querySelector("td").textContent).toBe("x");
    [...page.querySelectorAll("table, td, b")].forEach((el) => {
      expect(el.getAttributeNames().filter((k) => /^on|style/.test(k))).toEqual(
        [],
      );
      expect(el.id).not.toBe("root");
    });
  });

  it("does not open the way to any other", () => {
    const page = draw(
      'A <b>word</b> <script>go()</script> <img src=x onerror=go()> <a href="//x">x</a>\n\n<div><iframe src="//x"></iframe><b>in it</b></div>\n\n<table><tr><td><svg onload=go()></td></tr></table>',
    );
    expect(
      page.querySelector("script, img, iframe, svg, a, div div iframe"),
    ).toBeNull();
    expect(page.querySelectorAll("b")).toHaveLength(1);
    expect(page.textContent).toContain("<script>go()</script>");
    expect(page.textContent).toContain('<iframe src="//x">');
    expect(page.textContent).toContain("<svg onload=go()>");
  });

  it("stays characters where a sentence speaks of a tag", () => {
    const page = draw("Put it into a <b> tag, or use `<br>` in the code.");
    expect(page.querySelector("b, br")).toBeNull();
    expect(page.textContent).toBe(
      "Put it into a <b> tag, or use <br> in the code.",
    );
  });

  it("stays characters in a remark", () => {
    const page = draw("One<br>two <b>bold</b>", "note");
    expect(page.querySelector("b, br")).toBeNull();
    expect(page.textContent).toContain("<b>bold</b>");
  });

  it("can be taken out of a text", () => {
    expect(hasSimpleHtml("a < b and c > d")).toBe(false);
    expect(hasSimpleHtml("<button>")).toBe(false);
    expect(hasSimpleHtml("a<BR />b")).toBe(true);
    // Asked twice it says the same.
    expect(hasSimpleHtml("a<BR />b")).toBe(true);
    expect(withoutSimpleHtml("a<br>b <b>c</b>")).toBe("a b  c ");
  });
});

describe("a piece of code", () => {
  it("wraps its lines when somebody asks for it", () => {
    const page = draw("```python\nprint('a')\nprint('b')\n```");
    const button = screen.getByText("Wrap lines");
    expect(button).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-pressed", "true");
    expect(page.querySelector("pre")).toHaveAttribute("data-wraps");
    fireEvent.click(button);
    expect(page.querySelector("pre")).not.toHaveAttribute("data-wraps");
  });
});
