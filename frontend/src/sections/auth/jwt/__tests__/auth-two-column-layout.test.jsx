import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import AuthClassicLayout from "src/layouts/auth/classic";
import AuthTwoColumnLayout from "../auth-two-column-layout";

vi.mock("../RightSectionAuth", () => ({
  default: () => <div>promo panel</div>,
}));

// jsdom does not evaluate media queries, so read the CSS that MUI/emotion
// generated for an element: the rules that apply on a phone ("base": no media
// query, or the `xs` query `min-width:0px`) and the rules inside the
// `min-width` media query for the given breakpoint.
const cssFor = (el, minWidthPx) => {
  const classes = [...el.classList].map((c) => `.${c}`);
  const matches = (rule) =>
    rule.selectorText &&
    classes.some((c) => rule.selectorText.split(/[\s,>+~:]/).includes(c));
  let base = "";
  let atBreakpoint = "";
  for (const sheet of document.styleSheets) {
    for (const rule of sheet.cssRules) {
      if (matches(rule)) base += rule.style.cssText;
      const media = rule.media?.mediaText.replace(/\s/g, "");
      const inMedia = (inner) => (matches(inner) ? inner.style.cssText : "");
      if (media === "(min-width:0px)") {
        base += [...rule.cssRules].map(inMedia).join("");
      } else if (media === `(min-width:${minWidthPx}px)`) {
        atBreakpoint += [...rule.cssRules].map(inMedia).join("");
      }
    }
  }
  return { base, atBreakpoint };
};

const MD = 900;
const LG = 1200;

describe("AuthTwoColumnLayout", () => {
  it("renders the form content and the promo panel", () => {
    render(
      <AuthTwoColumnLayout>
        <form aria-label="login form" />
      </AuthTwoColumnLayout>,
    );

    expect(screen.getByRole("form", { name: "login form" })).toBeTruthy();
    expect(screen.getByText("promo panel")).toBeTruthy();
  });

  it("gives the form the full width on phones and half from md up", () => {
    render(<AuthTwoColumnLayout />);

    const { base, atBreakpoint } = cssFor(
      screen.getByTestId("auth-form-pane"),
      MD,
    );
    expect(base).toContain("width: 100%");
    expect(atBreakpoint).toContain("width: 50%");
  });

  it("hides the promo panel on phones and shows it from md up", () => {
    render(<AuthTwoColumnLayout />);

    const { base, atBreakpoint } = cssFor(
      screen.getByTestId("auth-aside-pane"),
      MD,
    );
    expect(base).toContain("display: none");
    expect(atBreakpoint).toContain("display: block");
  });

  it("stacks the columns on phones and puts them side by side from md up", () => {
    render(<AuthTwoColumnLayout />);

    const { base, atBreakpoint } = cssFor(
      screen.getByTestId("auth-two-column-layout"),
      MD,
    );
    expect(base).toContain("flex-direction: column");
    expect(atBreakpoint).toContain("flex-direction: row");
  });
});

describe("AuthClassicLayout", () => {
  it("only pins the 1200px desktop min-width from lg up", () => {
    const { container } = render(
      <AuthClassicLayout>
        <div />
      </AuthClassicLayout>,
    );

    const { base, atBreakpoint } = cssFor(container.querySelector("main"), LG);
    expect(base).not.toContain("min-width: 1200px");
    expect(atBreakpoint).toContain("min-width: 1200px");
  });
});
