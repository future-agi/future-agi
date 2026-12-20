import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import ClientSetupGuide from "../ClientSetupGuide";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, width }) => (
    <span data-testid="icon" data-icon={icon} data-width={width} />
  ),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const renderGuide = () =>
  render(
    <ClientSetupGuide config={{ mcp_url: "http://192.0.2.10:8000/mcp" }} />,
  );

// Every CSS rule the page has injected, as text.
const injectedCss = () =>
  [...document.querySelectorAll("style")].map((s) => s.textContent).join("\n");

// True when one of the element's own style rules uses `needle`.
function ownRuleUses(el, needle) {
  const css = injectedCss();
  return [...el.classList]
    .filter((c) => c.startsWith("css-"))
    .some((cls) => {
      const own = new RegExp(`\\.${cls}\\{[^}]*`, "g");
      return (css.match(own) || []).some((rule) => rule.includes(needle));
    });
}

describe("MCP one-click install callout", () => {
  it("names the product as Future AGI on every client tab", () => {
    renderGuide();
    for (const name of ["Cursor", "Claude Code", "VS Code"]) {
      fireEvent.click(screen.getByRole("tab", { name }));
      const callout = screen.getByRole("alert");
      expect(callout.textContent).toContain("Future AGI");
      expect(callout.textContent).not.toContain("FutureAGI");
    }
  });

  it("lets the action drop under the text when the row is narrow", () => {
    renderGuide();
    expect(getComputedStyle(screen.getByRole("alert")).flexWrap).toBe("wrap");
  });

  it("keeps its text and button clear of the floating Ask AI button", () => {
    renderGuide();
    expect(ownRuleUses(screen.getByRole("alert"), "--fa-fab-inset")).toBe(true);
  });
});

describe("MCP copy buttons", () => {
  it("draw the URL copy and the config copy at one icon size", () => {
    renderGuide();
    const iconWidth = (name) =>
      screen
        .getByRole("button", { name })
        .querySelector("[data-icon='solar:copy-linear']")
        .getAttribute("data-width");
    expect(iconWidth("Copy URL")).toBe(iconWidth("Copy"));
  });
});
