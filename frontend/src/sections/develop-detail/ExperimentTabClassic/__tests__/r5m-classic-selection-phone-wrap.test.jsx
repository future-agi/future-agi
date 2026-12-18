import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { afterEach, expect, it, vi } from "vitest";
import ExperimentTabHeader from "../ExperimentTabHeader";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme();
const client = new QueryClient();
const noop = () => {};

function openSelection() {
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <ExperimentTabHeader
          tabRef={{ current: null }}
          experimentSearch=""
          setExperimentSearch={noop}
          rowSelected={[{ id: "first" }, { id: "second" }]}
          setRowSelected={noop}
          onCompare={noop}
        />
      </QueryClientProvider>
    </ThemeProvider>,
  );
  const bar = screen.getByText("2 selected").parentElement;
  const actions = within(bar).getByRole("button", {
    name: "Compare",
  }).parentElement;
  return { header: bar.parentElement, bar, actions };
}

// jsdom has no layout and doesn't apply media queries to computed styles.
// Read the Emotion rules that would apply to each element at this width.
function responsiveStyle(el, property, width) {
  let value = "";
  const selectors = new Set([...el.classList].map((name) => `.${name}`));
  function visit(rules) {
    for (const rule of rules) {
      if (rule.media) {
        const matches = [
          ...rule.media.mediaText.matchAll(
            /\((min|max)-width:\s*([\d.]+)px\)/g,
          ),
        ].every(([, range, bound]) =>
          range === "min" ? width >= +bound : width <= +bound,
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

afterEach(() => {
  cleanup();
  client.clear();
});

it("puts classic selection below Search and lets all four actions wrap on phones", () => {
  const { header, bar, actions } = openSelection();
  for (const name of ["Compare", "Re-Run", "Delete", "Cancel"]) {
    const button = within(actions).getByRole("button", { name });
    expect(button).toBeVisible();
    expect(button).toBeEnabled();
  }
  for (const width of [360, 390]) {
    expect(responsiveStyle(header, "flex-direction", width)).toBe("column");
    expect(responsiveStyle(bar, "align-items", width)).toBe("stretch");
    expect(responsiveStyle(actions, "flex-wrap", width)).toBe("wrap");
  }
});

it("keeps the classic selection actions in the original horizontal layout from sm up", () => {
  const { header, bar, actions } = openSelection();
  for (const width of [600, 768, 1440]) {
    expect(responsiveStyle(header, "flex-direction", width)).toBe("row");
    expect(responsiveStyle(bar, "align-items", width)).toBe("center");
    expect(responsiveStyle(actions, "flex-wrap", width)).toBe("");
  }
});
