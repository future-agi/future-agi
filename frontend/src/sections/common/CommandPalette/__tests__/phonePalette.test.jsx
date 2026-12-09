/* eslint-disable react/prop-types */
// The command palette at 390 px and at 1440 px: a placeholder that fits a
// phone and makes no scope claim of its own (the footer line says what is
// searched), no key hints on a touch screen (a close button instead), and
// Go to rows that show the destination without repeating "Go to".
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import CommandPalette from "../CommandPalette";
import { useCommandStore } from "../commandRegistry";

vi.mock("../providers", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetCommands: () => [],
  useDatasetKind: () => null,
  useRowCommands: () => [],
  useRunCommands: () => ({ commands: [], status: "disabled" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    isReady: true,
    currentOrganizationId: "org-a",
    orgLevel: 8,
  }),
}));
vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("src/layouts/dashboard/config-navigation", () => ({
  useNavData: () => [
    {
      subheader: "OBSERVE",
      items: [{ title: "Tracing", path: "/dashboard/observe" }],
    },
  ],
}));

const PLACEHOLDER = "Search or type a command…";

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    let matches = Boolean(max || min);
    if (max && width > Number(max[1])) matches = false;
    if (min && width < Number(min[1])) matches = false;
    return {
      matches,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    };
  };
};

async function openPalette(width) {
  setViewport(width);
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={["/dashboard/develop"]}>
        <CommandPalette />
      </MemoryRouter>
    </ThemeProvider>,
  );
  fireEvent.keyDown(document.body, { key: "k", metaKey: true });
  return screen.findByRole("dialog", { name: "Command palette" });
}

beforeEach(() => {
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
  window.localStorage.clear();
});
afterEach(() => {
  cleanup();
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
  setViewport(1440);
});

describe("command palette on a phone", () => {
  it("has a short placeholder and no key hints at 390 px", async () => {
    const dialog = await openPalette(390);
    const input = within(dialog).getByRole("combobox", { name: "Command" });
    expect(input).toHaveAttribute("placeholder", PLACEHOLDER);
    // No key caps anywhere: not in the field, the rows or the footer.
    expect(dialog.querySelectorAll("kbd")).toHaveLength(0);
    expect(within(dialog).queryByText("Move")).toBeNull();
    expect(within(dialog).queryByText(/Open ↵/)).toBeNull();
    // What the palette searches is said once, in the footer.
    expect(within(dialog).getByTestId("palette-scope")).toHaveTextContent(
      /^Searching /,
    );
    // A touch screen has no Esc key: a close button stands in for it.
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Close command palette" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Command palette" }),
      ).not.toBeInTheDocument(),
    );
  });

  it("keeps the key hints and the same placeholder at 1440 px", async () => {
    const dialog = await openPalette(1440);
    const input = within(dialog).getByRole("combobox", { name: "Command" });
    expect(input).toHaveAttribute("placeholder", PLACEHOLDER);
    const caps = Array.from(dialog.querySelectorAll("kbd")).map(
      (cap) => cap.textContent,
    );
    expect(caps).toContain("Esc");
    expect(within(dialog).getByText("Move")).toBeVisible();
    expect(
      within(dialog).queryByRole("button", { name: "Close command palette" }),
    ).toBeNull();
  });

  it.each([390, 1440])(
    "Go to rows at %i px show the destination, not Go to again",
    async (width) => {
      const dialog = await openPalette(width);
      const group = dialog.querySelector('[data-palette-group="Go to"]');
      expect(group).not.toBeNull();
      const links = within(group)
        .getAllByRole("option")
        .filter((option) => /^Go to /.test(option.textContent));
      expect(links.length).toBeGreaterThan(0);
      for (const option of links) {
        // Screen readers still hear "Go to <page>".
        expect(option).toHaveAccessibleName(/^Go to /);
        // The words sit in a visually hidden span; what shows is the page.
        const prefix = option.querySelector("[data-palette-hidden-prefix]");
        expect(prefix).not.toBeNull();
        expect(prefix.textContent).toBe("Go to ");
        expect(getComputedStyle(prefix).position).toBe("absolute");
        expect(getComputedStyle(prefix).overflow).toBe("hidden");
        const shown = Array.from(prefix.parentElement.childNodes)
          .filter((node) => node !== prefix)
          .map((node) => node.textContent)
          .join("");
        expect(shown.length).toBeGreaterThan(0);
        expect(shown).not.toMatch(/^Go to/);
      }
    },
  );
});
