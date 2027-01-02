// The "?" sheet's Global section lists the command palette's shortcuts:
// Cmd/Ctrl+K, Cmd/Ctrl+Shift+P and Cmd/Ctrl+Shift+K. Where the browser keeps a
// key for itself (Firefox: a private window), the row stays and names only the
// keys that reach the page.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { MOD_KEY_LABEL } from "src/utils/keymap";
import { registerPaletteHost } from "src/sections/common/CommandPalette/shortcutOwner";
import ShortcutSheet from "../ShortcutSheet";

const ON_MAC = MOD_KEY_LABEL === "⌘";
const PALETTE_CAPS = ON_MAC
  ? ["⌘K", "⌘⇧P", "⌘⇧K"]
  : ["Ctrl+K", "Ctrl+Shift+P", "Ctrl+Shift+K"];
const FIREFOX_PALETTE_CAPS = ON_MAC
  ? ["⌘K", "⌘⇧K"]
  : ["Ctrl+K", "Ctrl+Shift+K"];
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
    "names every palette key, and no Falcon AI key, on %s",
    () => {
      mountPalette();
      render(<ShortcutSheet open onClose={() => {}} surface="global" />);
      expect(screen.getByText("Global")).toBeInTheDocument();
      const palette = row("palette");
      expect(within(palette).getByText(PALETTE_ROW)).toBeInTheDocument();
      expect(capsOf(palette)).toEqual(PALETTE_CAPS);
      expect(row("paletteK")).toBeNull();
      // The sheet does not know whether Falcon AI is allowed here.
      expect(screen.queryByText("Ask Falcon AI")).toBeNull();
    },
  );

  it("finds the palette row by its words", () => {
    mountPalette();
    render(
      <ShortcutSheet
        open
        onClose={() => {}}
        surface="global"
        query="command palette"
      />,
    );
    expect(within(row("palette")).getByText(PALETTE_ROW)).toBeInTheDocument();
  });

  it("leaves out the palette key the browser keeps", () => {
    mountPalette();
    setUserAgent(FIREFOX);
    render(<ShortcutSheet open onClose={() => {}} surface="global" />);
    const palette = row("palette");
    expect(within(palette).getByText(PALETTE_ROW)).toBeInTheDocument();
    expect(capsOf(palette)).toEqual(FIREFOX_PALETTE_CAPS);
  });
});
