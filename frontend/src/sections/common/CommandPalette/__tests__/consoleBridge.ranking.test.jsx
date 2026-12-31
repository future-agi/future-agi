// The Console home and Console chat share most of their search words. Typing
// one link's full name has to list that link first, because Enter opens the
// first row.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import CommandPalette from "../CommandPalette";
import { rankCommands, useCommandStore } from "../commandRegistry";
import { consoleLinks } from "../consoleBridge";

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

const HOME = { id: "go.console", href: "/dashboard/console" };
const CHAT = { id: "go.console.chat", href: "/dashboard/console/chat" };

function CurrentPath() {
  return <div data-testid="current-path">{useLocation().pathname}</div>;
}

async function openPalette() {
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={["/dashboard/evaluations"]}>
        <CurrentPath />
        <CommandPalette />
      </MemoryRouter>
    </ThemeProvider>,
  );
  act(() => useShortcutStore.getState().setPaletteOpen(true));
  return screen.findByRole("combobox", { name: "Command" });
}

const rankedIds = (query) =>
  rankCommands(consoleLinks(), query).map((link) => link.id);

beforeEach(() => {
  useCommandStore.setState({ sources: { "app-pages": consoleLinks() } });
  useShortcutStore.getState().setPaletteOpen(false);
  window.localStorage.clear();
});

afterEach(() => {
  cleanup();
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
});

describe("typing a Console link's name in the palette", () => {
  it.each([
    ["Console chat", CHAT],
    ["console chat", CHAT],
    ["CONSOLE CHAT", CHAT],
    ["Omega Console", HOME],
    ["omega console", HOME],
  ])("%s lists its link first and Enter opens it", async (query, link) => {
    const input = await openPalette();
    const path = screen.getByTestId("current-path");
    fireEvent.change(input, { target: { value: query } });

    const [first] = screen.getAllByRole("option");
    expect(first).toHaveAttribute("data-command", link.id);
    expect(first).toHaveAttribute("aria-selected", "true");

    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(path.textContent).toBe(link.href));
  });
});

describe("the Console links' other search words", () => {
  it.each([
    ["console", [HOME.id, CHAT.id]],
    ["omega", [HOME.id, CHAT.id]],
    ["agents", [HOME.id, CHAT.id]],
    ["chat", [CHAT.id, HOME.id]],
    ["Go to Omega Console", [HOME.id, CHAT.id]],
    ["Go to Console chat", [CHAT.id, HOME.id]],
    ["/dashboard/console/chat", [CHAT.id]],
  ])("%s lists every link it matches, best first", (query, ids) => {
    expect(rankedIds(query)).toEqual(ids);
  });

  it("keeps each link's label and address", () => {
    expect(consoleLinks().map(({ label, href }) => [label, href])).toEqual([
      ["Go to Omega Console", HOME.href],
      ["Go to Console chat", CHAT.href],
    ]);
  });
});
