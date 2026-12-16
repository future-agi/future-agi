// The Console tab (/dashboard/console/*) renders outside the dashboard
// layout, so its own layout has to mount the app's command palette, or
// Cmd/Ctrl+K does nothing anywhere on the tab.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsContext } from "src/components/settings/context/settings-context";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { appPaletteOwnsCommandShortcut } from "src/sections/common/CommandPalette/shortcutOwner";

import OmegaConsoleLayout from "../OmegaConsoleLayout";
import { ShellTestProviders, ensureWebStorage } from "./test-providers";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "u1" }, logout: () => {} }),
}));

const settings = {
  themeMode: "light",
  themeDirection: "ltr",
  themeContrast: "default",
  themeLayout: "vertical",
  themeColorPresets: "purple",
  themeStretch: false,
  onUpdate: () => {},
};

function Harness() {
  return (
    <ShellTestProviders>
      <SettingsContext.Provider value={settings}>
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <OmegaConsoleLayout>
            <div data-testid="frame-page" />
          </OmegaConsoleLayout>
        </MemoryRouter>
      </SettingsContext.Provider>
    </ShellTestProviders>
  );
}

describe("OmegaConsoleLayout: the app command palette", () => {
  beforeEach(() => {
    ensureWebStorage();
    act(() => useShortcutStore.getState().setPaletteOpen(false));
  });
  afterEach(() => {
    cleanup();
    act(() => useShortcutStore.getState().setPaletteOpen(false));
  });

  it("mounts a palette host on the Console tab", () => {
    expect(appPaletteOwnsCommandShortcut()).toBe(false);
    render(<Harness />);
    expect(appPaletteOwnsCommandShortcut()).toBe(true);
    cleanup();
    expect(appPaletteOwnsCommandShortcut()).toBe(false);
  });

  it("opens the palette with the keyboard shortcut", async () => {
    render(<Harness />);
    expect(screen.queryByRole("dialog")).toBeNull();

    await act(async () => {
      fireEvent.keyDown(window, { key: "k", ctrlKey: true, shiftKey: true });
    });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
    expect(
      await screen.findByPlaceholderText("Search or type a command…"),
    ).toBeInTheDocument();
  });

  it("opens the palette when the Console asks for it through the store", async () => {
    render(<Harness />);
    await act(async () => useShortcutStore.getState().setPaletteOpen(true));
    expect(
      await screen.findByPlaceholderText("Search or type a command…"),
    ).toBeInTheDocument();
  });
});
