import React from "react";
import { Button } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { afterEach, expect, it, vi } from "vitest";
import TopBar from "../TopBar";

function mount() {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      return { width: this.hasAttribute("data-action-bar") ? 336 : 45 };
    },
  );
  const noop = vi.fn();
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <MemoryRouter>
        <TopBar
          row={{ id: "task-1234", label: "T1", title: "Where is my parcel?" }}
          backLabel="Experiments"
          onBack={noop}
          onCopyLink={noop}
          onAskFalcon={noop}
          lanePicker={<Button data-lane-picker-btn>Lanes</Button>}
        />
      </MemoryRouter>
    </ThemeProvider>,
  );
  const header = screen.getByRole("banner");
  return { header, actions: header.querySelector("[data-action-bar]") };
}

// jsdom doesn't evaluate media queries (or do layout). Follow the generated
// CSS cascade at the tested widths; the browser covers actual hit targets.
function responsiveStyle(node, property, width) {
  const selectors = new Set([...node.classList].map((c) => `.${c}`));
  let value = "";
  function visit(rules) {
    for (const rule of rules) {
      if (rule.media) {
        const matches = [
          ...rule.media.mediaText.matchAll(
            /\((min|max)-width:\s*([\d.]+)px\)/g,
          ),
        ].every(([, bound, px]) =>
          bound === "min" ? width >= +px : width <= +px,
        );
        if (matches) visit(rule.cssRules);
      } else if (selectors.has(rule.selectorText)) {
        value = rule.style.getPropertyValue(property) || value;
      }
    }
  }
  for (const sheet of document.styleSheets) visit(sheet.cssRules);
  return value;
}

afterEach(() => vi.restoreAllMocks());

it("gives the compare actions their own row on phone widths", () => {
  const { header, actions } = mount();
  for (const label of [
    /copy task id/i,
    /expected:/i,
    /lanes/i,
    /copy link/i,
    /ask falcon/i,
  ]) {
    expect(within(header).getByRole("button", { name: label })).toBeEnabled();
  }
  for (const width of [360, 390]) {
    expect(responsiveStyle(header, "flex-wrap", width)).toBe("wrap");
    expect(responsiveStyle(header, "height", width)).toBe("auto");
    expect(responsiveStyle(actions, "flex-basis", width)).toBe("100%");
    expect(responsiveStyle(actions, "min-width", width)).toBe("0");
  }
});

it("keeps the original single-row compare header from sm up", () => {
  const { header, actions } = mount();
  for (const width of [600, 768, 1440]) {
    expect(responsiveStyle(header, "flex-wrap", width)).toBe("");
    expect(responsiveStyle(header, "height", width)).toBe("40px");
    expect(responsiveStyle(actions, "flex-basis", width)).toBe("");
    expect(responsiveStyle(actions, "min-width", width)).toBe("330px");
  }
});
