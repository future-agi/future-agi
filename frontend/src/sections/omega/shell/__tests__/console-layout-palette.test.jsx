// The Console tab (/dashboard/console/*) renders outside the dashboard
// layout, so its own layout has to mount the app's command palette, or its
// shortcut does nothing anywhere on the tab. The palette loads in its own
// chunk after the page paints, so the tests wait for it to register.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsContext } from "src/components/settings/context/settings-context";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { appPaletteOwnsCommandShortcut } from "src/sections/common/CommandPalette/shortcutOwner";
// The layout loads the palette host lazily. Importing it here loads it while
// the file is collected, so each test waits only for the lazy mount itself.
import "src/sections/common/CommandPalette/ConsolePaletteHost";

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

// The layout's palette loads in its own chunk, slowly on a busy machine.
const paletteMounted = () =>
  waitFor(() => expect(appPaletteOwnsCommandShortcut()).toBe(true), {
    timeout: 25000,
  });

describe("OmegaConsoleLayout: the app command palette", () => {
  beforeEach(() => {
    ensureWebStorage();
    act(() => useShortcutStore.getState().setPaletteOpen(false));
  });
  afterEach(() => {
    cleanup();
    act(() => useShortcutStore.getState().setPaletteOpen(false));
  });

  it("mounts a palette host on the Console tab", async () => {
    expect(appPaletteOwnsCommandShortcut()).toBe(false);
    render(<Harness />);
    await paletteMounted();
    cleanup();
    expect(appPaletteOwnsCommandShortcut()).toBe(false);
  });

  it("opens the palette with the keyboard shortcut", async () => {
    render(<Harness />);
    await paletteMounted();
    expect(screen.queryByRole("dialog")).toBeNull();

    await act(async () => {
      fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
    expect(
      await screen.findByPlaceholderText("Search or type a command…"),
    ).toBeInTheDocument();
  });

  it("does not leave the palette marked open when the tab goes away", async () => {
    render(<Harness />);
    await paletteMounted();
    await act(async () => useShortcutStore.getState().setPaletteOpen(true));
    expect(
      await screen.findByPlaceholderText("Search or type a command…"),
    ).toBeInTheDocument();

    cleanup();
    expect(useShortcutStore.getState().paletteOpen).toBe(false);
  });

  it("opens the palette when the Console asks for it through the store", async () => {
    render(<Harness />);
    await paletteMounted();
    await act(async () => useShortcutStore.getState().setPaletteOpen(true));
    expect(
      await screen.findByPlaceholderText("Search or type a command…"),
    ).toBeInTheDocument();
  });
});
