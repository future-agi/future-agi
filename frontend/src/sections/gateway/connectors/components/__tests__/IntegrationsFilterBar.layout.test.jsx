import React from "react";
import { describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { toggleButton } from "src/theme/overrides/components/toggle-button";

import IntegrationsFilterBar from "../IntegrationsFilterBar";

// The app's segmented-control override (theme/overrides/components/
// toggle-button.js) draws a track with 2 px of padding around the buttons.
const base = createTheme({ palette: palette("light"), typography });
const theme = createTheme({
  palette: palette("light"),
  typography,
  components: toggleButton(base),
});

const renderBar = (onChange = () => {}, filters = {}) =>
  render(
    <ThemeProvider theme={theme}>
      <IntegrationsFilterBar
        filters={{
          view: "all",
          search: "",
          category: null,
          auth: null,
          ...filters,
        }}
        onChange={onChange}
        categories={[
          { id: "productivity", label: "Productivity" },
          { id: "scheduling", label: "Scheduling" },
          {
            id: "customer-relationship-management",
            label: "Customer relationship management",
          },
        ]}
        canConnect
        connectedCount={0}
        authOptions={[
          { id: "api_key", label: "API key" },
          { id: "none", label: "No key" },
        ]}
      />
    </ThemeProvider>,
  );

// Every CSS rule in the page, as text: the <style> tags' text and the parsed
// sheets, so the check does not depend on how the styles were inserted.
const ruleText = (sheet) =>
  Array.from(sheet.cssRules || [], (rule) => rule.cssText);

const allCss = () => {
  const tags = Array.from(document.querySelectorAll("style"));
  const tagText = tags.map((tag) => tag.textContent);
  const sheets = Array.from(document.styleSheets);
  return [...tagText, ...sheets.flatMap(ruleText)].join("\n");
};

// The rules of this element's own emotion classes. jsdom 26 reports no
// computed value for a negative margin, so the rule text is read instead.
function ownRules(el) {
  const css = allCss();
  const classes = Array.from(el.classList).filter((c) => c.startsWith("css-"));
  const rule = (c) => css.match(new RegExp(`\\.${c}\\s*\\{[^}]*\\}`, "g"));
  return classes.flatMap((c) => rule(c) || []).join("\n");
}

// The gateway filter bar puts its search box on the row's bottom edge, where
// a labelled select's field sits. The view switch's track made the group
// 34 px, taller than the search box and the Auth select (32 px in the
// browser), so it set the row's height: the search box sat 1 px below the
// Auth select and off the buttons' centre line. The group takes its track
// padding back out of the row.
describe("Integrations filter bar (layout)", () => {
  it("keeps the view switch's track padding out of the row's height", () => {
    renderBar();
    const group = screen.getByRole("group", { name: "Show" });
    const css = ownRules(group);
    const padding = css.match(/padding:\s*(\d+)px/);
    expect(padding?.[1]).toBe("2");
    expect(css).toMatch(new RegExp(`margin-top:\\s*-${padding[1]}px`));
    expect(css).toMatch(new RegExp(`margin-bottom:\\s*-${padding[1]}px`));
  });
});

it("keeps search actions, facet labels, wrapping, and focus styles in the toolbar", async () => {
  const user = userEvent.setup();
  renderBar();
  const search = screen.getByRole("textbox", { name: "Search apps" });
  const submit = screen.getByRole("button", { name: "Search apps" });
  await user.click(submit);
  expect(search).toHaveFocus();
  expect(ownRules(submit)).toMatch(/min-(width|height):\s*44px/);
  const group = screen.getByRole("group", { name: "Category" });
  expect(ownRules(group)).toMatch(/flex-wrap:\s*wrap/);
  expect(within(group).getByText("Category")).toBeVisible();
  expect(within(group).getByRole("button", { name: "All" })).toHaveAttribute(
    "aria-pressed",
    "true",
  );
  expect(
    within(group).getByRole("button", { name: "Scheduling" }),
  ).toBeVisible();
  expect(screen.getByRole("combobox", { name: "Availability" })).toBeVisible();
  await user.click(screen.getByRole("combobox", { name: "Auth" }));
  const option = screen.getByRole("option", { name: "API key" });
  expect(ownRules(option)).toMatch(/min-height:\s*44px/);
  expect(allCss()).toMatch(/outline:\s*2px solid/);
  expect(allCss()).toMatch(/outline-offset:\s*2px/);
});

it("chooses a complete Auth option with the keyboard and does not truncate it", async () => {
  const onChange = vi.fn();
  const user = userEvent.setup();
  renderBar(onChange);
  screen.getByRole("combobox", { name: "Auth" }).focus();
  await user.keyboard("[ArrowDown]");
  expect(screen.getByRole("option", { name: "API key" })).toBeVisible();
  await user.keyboard("[ArrowDown][Enter]");
  expect(onChange).toHaveBeenCalledWith(
    expect.objectContaining({ auth: "api_key" }),
  );
});

// Cmd/Ctrl+K opens the command palette on every page, so the bar neither names
// nor takes it. `/` is the app's key for a page's search field.
it("names the / key on an empty search and leaves Cmd/Ctrl+K alone", () => {
  const { container, unmount } = renderBar();
  expect(container.querySelector("kbd")).toHaveTextContent(/^\/$/);
  // True when nothing prevented the key's default.
  expect(fireEvent.keyDown(document.body, { key: "k", ctrlKey: true })).toBe(
    true,
  );
  expect(
    screen.getByRole("textbox", { name: "Search apps" }),
  ).not.toHaveFocus();
  unmount();
  expect(
    renderBar(() => {}, { search: "slack" }).container.querySelector("kbd"),
  ).toBeNull();
});
