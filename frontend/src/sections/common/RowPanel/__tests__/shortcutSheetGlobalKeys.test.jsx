// The "?" sheet's Global section: the command palette's row names its key,
// Cmd/Ctrl+Shift+P, and a second row names Cmd/Ctrl+K, which opens the same
// palette on every page (the Hub included). Where the browser keeps the
// first key for itself (Firefox: a private window), that row stays and names
// no key.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { MOD_KEY_LABEL } from "src/utils/keymap";
import { registerFalconCommandKOwner, registerPaletteHost } from "src/sections/common/CommandPalette/shortcutOwner";
import ShortcutSheet from "../ShortcutSheet";

const ON_MAC = MOD_KEY_LABEL === "⌘";
const PALETTE_CAP = ON_MAC ? "⌘⇧P" : "Ctrl+Shift+P";
const COMMAND_K_CAP = ON_MAC ? "⌘K" : "Ctrl+K";
const FIREFOX =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:132.0) Gecko/20100101 Firefox/132.0";
const PALETTE_ROW = "Command palette: go to, search, run a command";

const setUserAgent = (userAgent) =>
  Object.defineProperty(window.navigator, "userAgent", {
    value: userAgent,
    configurable: true,
  });

const cleanups = [];
const mountPalette = () => cleanups.push(registerPaletteHost("dashboard"));

const row = (action) => document.querySelector(`[data-shortcut="${action}"]`);
const capsOf = (element) =>
  Array.from(element.querySelectorAll("kbd"), (kbd) => kbd.textContent);

describe("the ? sheet's Global keys", () => {
  afterEach(() => {
    cleanups.splice(0).forEach((off) => off());
    delete window.navigator.userAgent;
  });

  it.each(["a dashboard page", "the Hub"])(
    "names both of the palette's keys on %s, and no assistant key",
    () => {
      mountPalette();
      render(<ShortcutSheet open onClose={() => {}} surface="global" />);
      expect(screen.getByText("Global")).toBeInTheDocument();
      const palette = row("palette");
      expect(within(palette).getByText(PALETTE_ROW)).toBeInTheDocument();
      expect(capsOf(palette)).toEqual([PALETTE_CAP]);
      const commandKey = row("paletteK");
      expect(
        within(commandKey).getByText("Command palette"),
      ).toBeInTheDocument();
      expect(capsOf(commandKey)).toEqual([COMMAND_K_CAP]);
      expect(row("assistant")).toBeNull();
      expect(screen.queryByText("Ask Falcon AI")).toBeNull();
    },
  );

  it("finds the Cmd/Ctrl+K row by its words", () => {
    mountPalette();
    render(
      <ShortcutSheet
        open
        onClose={() => {}}
        surface="global"
        query="command palette"
      />,
    );
    expect(
      within(row("paletteK")).getByText("Command palette"),
    ).toBeInTheDocument();
    expect(within(row("palette")).getByText(PALETTE_ROW)).toBeInTheDocument();
  });

  it("names no key for the palette where the browser keeps it", () => {
    mountPalette();
    setUserAgent(FIREFOX);
    render(<ShortcutSheet open onClose={() => {}} surface="global" />);
    const palette = row("palette");
    expect(within(palette).getByText(PALETTE_ROW)).toBeInTheDocument();
    expect(capsOf(palette)).toEqual([]);
    expect(capsOf(row("paletteK"))).toEqual([COMMAND_K_CAP]);
  });

  it("names Falcon AI for Cmd/Ctrl+K when Falcon AI owns the shortcut on the page", () => {
    mountPalette();
    const unmountFalcon = registerFalconCommandKOwner("falcon-ai-fab");
    try {
      render(
        <ShortcutSheet
          open
          onClose={() => {}}
          surface="global"
          query="falcon ai"
        />,
      );
      const commandKey = row("paletteK");
      expect(within(commandKey).getByText("Falcon AI")).toBeInTheDocument();
      expect(capsOf(commandKey)).toEqual([COMMAND_K_CAP]);
    } finally {
      unmountFalcon();
    }
  });
});
