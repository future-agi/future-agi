// The Console page wires the palette bridge (CommandPalette/consoleBridge.js)
// to its frame: once the Console is connected, its Cmd/Ctrl+K opens the app
// palette, its commands are listed there, and picking one runs it in the
// Console. Before it connects, or from any other window, nothing counts.
import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMBED_STATUS } from "src/sections/omega/embed";
import { resetConsoleInboxForTests } from "src/sections/omega/shell/console-inbox";
import { resetConsoleAccessForTests } from "src/sections/omega/shell/omega-access";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { useCommandStore } from "src/sections/common/CommandPalette/commandRegistry";
import {
  CONSOLE_SOURCE,
  PALETTE_MESSAGE,
} from "src/sections/common/CommandPalette/consoleBridge";

import ConsoleFramePage from "../ConsoleFramePage";

vi.mock("@sentry/react", () => ({
  captureEvent: vi.fn(),
  addBreadcrumb: vi.fn(),
  startInactiveSpan: vi.fn(() => ({ end: () => {} })),
}));
vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({ frameShown: false, setFrameShown: () => {} }),
}));

const ORIGIN = window.location.origin;
const DOC = "AAECAwQFBgcICQoLDA0ODw";

const mint = () =>
  vi.fn(async ({ count = 1 } = {}) => {
    const tokens = Array.from(
      { length: count },
      (_, i) => `omega_delegate_p${i}`,
    );
    return { token: tokens[0], tokens, expiresAt: 0 };
  });

const renderPage = () =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={<ConsoleFramePage mintAssertion={mint()} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );

const frame = () => screen.getByTestId("omega-embed-frame");
const pageState = () => screen.getByTestId("omega-tab-console").dataset.state;
const post = (data, { origin = ORIGIN, source } = {}) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin,
        source: source === undefined ? frame().contentWindow : source,
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
const connect = async () => {
  await act(async () => fireEvent.load(frame()));
  await post({ type: "embed.hello", protocol: "omega-embed/1", doc: DOC });
  await post({ type: "embed.gate", state: "ready", doc: DOC });
  expect(pageState()).toBe(EMBED_STATUS.connected);
};
const paletteOpen = () => useShortcutStore.getState().paletteOpen;
const consoleCommands = () =>
  useCommandStore.getState().sources[CONSOLE_SOURCE] ?? [];
const COMMANDS = [
  { id: "agents.new", title: "New agent", group: "Agents" },
  { id: "runs.open", title: "Open runs", keywords: ["history"] },
];

beforeEach(() => {
  act(() => useShortcutStore.getState().setPaletteOpen(false));
});

afterEach(() => {
  act(() => {
    resetConsoleInboxForTests();
    resetConsoleAccessForTests();
    useShortcutStore.getState().setPaletteOpen(false);
  });
  vi.restoreAllMocks();
});

describe("Console frame: the palette bridge", () => {
  it("ignores palette messages until the Console is connected", async () => {
    renderPage();
    vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(() => {});
    await post({ type: PALETTE_MESSAGE.open });
    await post({ type: PALETTE_MESSAGE.commands, commands: COMMANDS });
    expect(paletteOpen()).toBe(false);
    expect(consoleCommands()).toEqual([]);
  });

  it("opens the app palette when the connected Console asks", async () => {
    renderPage();
    vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(() => {});
    await connect();

    // Not from the frame's window, or not from its origin: ignored.
    await post({ type: PALETTE_MESSAGE.open }, { source: window });
    await post(
      { type: PALETTE_MESSAGE.open },
      { origin: "https://elsewhere.example" },
    );
    expect(paletteOpen()).toBe(false);

    await post({ type: PALETTE_MESSAGE.open });
    expect(paletteOpen()).toBe(true);
  });

  it("lists the Console's commands and runs a picked one in the Console", async () => {
    renderPage();
    const posted = [];
    vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(
      (message, targetOrigin) => posted.push({ message, targetOrigin }),
    );
    await connect();

    await post({ type: PALETTE_MESSAGE.commands, commands: COMMANDS });
    const listed = consoleCommands();
    expect(listed.map((c) => [c.id, c.label])).toEqual([
      ["console.agents.new", "New agent"],
      ["console.runs.open", "Open runs"],
    ]);

    act(() => listed[0].run({}));
    expect(
      posted.filter((p) => p.message.type === PALETTE_MESSAGE.run),
    ).toEqual([
      {
        message: { type: PALETTE_MESSAGE.run, id: "agents.new" },
        targetOrigin: ORIGIN,
      },
    ]);
  });
});
