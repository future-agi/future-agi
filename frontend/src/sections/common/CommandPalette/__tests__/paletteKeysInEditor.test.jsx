// Cmd/Ctrl+Shift+K is a code editor's "delete line", so the palette leaves it
// alone there; Cmd/Ctrl+Shift+P still opens the palette from an editor.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import CommandPalette from "../CommandPalette";
import { useCommandStore } from "../commandRegistry";

const h = vi.hoisted(() => ({ request: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: Object.assign(h.request, {
    defaults: { headers: { common: {} } },
    get: h.request,
    post: h.request,
  }),
  endpoints: {},
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));
vi.mock("../providers", () => ({
  datasetIdOfPath: () => null,
  useDatasetCommands: () => [],
  useDatasetKind: () => null,
  useGlobalCommands: () => [],
  useRowCommands: () => [],
  useRunCommands: () => ({ commands: [], status: "disabled" }),
}));

const paletteOpen = () => useShortcutStore.getState().paletteOpen;

// False when the palette took the key: it prevents the key's default.
const press = (target, key, modifier) =>
  fireEvent.keyDown(target, { key, shiftKey: true, [modifier]: true });

function renderPage() {
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={["/dashboard/evaluations"]}>
        <div className="monaco-editor">
          <textarea aria-label="Editor content" />
        </div>
        <input aria-label="Name" />
        <CommandPalette />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

beforeEach(() => {
  vi.stubGlobal("matchMedia", (query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
});

afterEach(() => {
  cleanup();
  useShortcutStore.getState().setPaletteOpen(false);
  vi.unstubAllGlobals();
});

describe.each(["metaKey", "ctrlKey"])("palette keys with %s", (modifier) => {
  it("leaves Shift+K to a focused code editor", () => {
    renderPage();
    const editor = screen.getByLabelText("Editor content");
    expect(press(editor, "K", modifier)).toBe(true);
    expect(paletteOpen()).toBe(false);
  });

  it("opens with Shift+P from a code editor", () => {
    renderPage();
    const editor = screen.getByLabelText("Editor content");
    expect(press(editor, "P", modifier)).toBe(false);
    expect(paletteOpen()).toBe(true);
  });

  it("opens with Shift+K from a plain text field", () => {
    renderPage();
    expect(press(screen.getByLabelText("Name"), "K", modifier)).toBe(false);
    expect(paletteOpen()).toBe(true);
  });
});
