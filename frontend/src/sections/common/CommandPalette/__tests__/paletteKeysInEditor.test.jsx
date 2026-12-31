// Cmd/Ctrl+K (chord prefix) and Cmd/Ctrl+Shift+K ("delete line") are a code
// editor's own, so the palette leaves them alone there; Cmd/Ctrl+Shift+P still
// opens the palette from an editor. With Falcon AI on the page, Cmd/Ctrl+K is
// the palette's and Cmd/Ctrl+I is Falcon AI's.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import FalconAIFab from "src/sections/falcon-ai/components/FalconAIFab";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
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
const falconOpen = () => useFalconStore.getState().isSidebarOpen;

// False when the palette took the key: it prevents the key's default.
const press = (target, key, modifier) =>
  fireEvent.keyDown(target, { key, shiftKey: true, [modifier]: true });
const pressPlain = (target, key, modifier) =>
  fireEvent.keyDown(target, { key, [modifier]: true });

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
        <FalconAIFab />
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
  useFalconStore.setState({ isSidebarOpen: false });
});

afterEach(() => {
  cleanup();
  useShortcutStore.getState().setPaletteOpen(false);
  useFalconStore.setState({ isSidebarOpen: false });
  vi.unstubAllGlobals();
});

describe.each(["metaKey", "ctrlKey"])("palette keys with %s", (modifier) => {
  it("opens and closes with K, and leaves Falcon AI closed", () => {
    renderPage();
    expect(pressPlain(document.body, "k", modifier)).toBe(false);
    expect(paletteOpen()).toBe(true);
    expect(pressPlain(document.body, "k", modifier)).toBe(false);
    expect(paletteOpen()).toBe(false);
    expect(falconOpen()).toBe(false);
  });

  it("opens Falcon AI, not the palette, with I", () => {
    renderPage();
    expect(pressPlain(document.body, "i", modifier)).toBe(false);
    expect(falconOpen()).toBe(true);
    expect(paletteOpen()).toBe(false);
  });

  it("leaves K to a focused code editor", () => {
    renderPage();
    const editor = screen.getByLabelText("Editor content");
    expect(pressPlain(editor, "k", modifier)).toBe(true);
    expect(paletteOpen()).toBe(false);
  });

  it("opens with K from a plain text field", () => {
    renderPage();
    expect(pressPlain(screen.getByLabelText("Name"), "k", modifier)).toBe(
      false,
    );
    expect(paletteOpen()).toBe(true);
  });

  it("does not take K with Alt held", () => {
    renderPage();
    expect(
      fireEvent.keyDown(document.body, {
        key: "k",
        altKey: true,
        [modifier]: true,
      }),
    ).toBe(true);
    expect(paletteOpen()).toBe(false);
  });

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
