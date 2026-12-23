// A slow line and a restarting server are a wait, not a broken installation.
import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMBED_STATUS, HELLO_TIMEOUT_MS } from "src/sections/omega/embed";

import ConsoleFramePage from "../ConsoleFramePage";
import { CONSOLE_LOAD_LIMIT_MS } from "../console-answer";
import {
  CONSOLE_KEY_CHECK_TIMEOUT_MS,
  CONSOLE_SLOW_AFTER_MS,
} from "../console-config";

vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({ frameShown: false, setFrameShown: () => {} }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: null, currentOrganizationRole: null }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: null,
    currentWorkspaceRole: null,
    currentWorkspaceId: null,
  }),
}));

const DOC = "AAECAwQFBgcICQoLDA0ODw";
const HELLO = { type: "embed.hello", protocol: "omega-embed/1", doc: DOC };
const BROKEN = "Omega Console isn't reachable from this deployment";
const NOTE = "This is taking longer than usual.";

const serving = (body, status = 200) =>
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(body, { status })),
  );
const servingConsole = () => serving(JSON.stringify({ build: "0123456789ab" }));

const open = () => {
  const mintAssertion = vi.fn(async () => ({
    token: "omega_delegate_eyJ.console.sig",
    expiresAt: 0,
  }));
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={<ConsoleFramePage mintAssertion={mintAssertion} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );
};

const frame = () => screen.getByTestId("omega-embed-frame");
const pageState = () => screen.getByTestId("omega-tab-console").dataset.state;
const load = () => act(() => fireEvent.load(frame()));
const pass = (ms) => act(async () => vi.advanceTimersByTimeAsync(ms));
const say = (data) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin: window.location.origin,
        source: frame().contentWindow,
      }),
    );
    await vi.advanceTimersByTimeAsync(0);
  });

beforeEach(() => {
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("ConsoleFramePage on a slow line", () => {
  it("says it takes longer while the frame loads, never that the installation is broken, and opens", async () => {
    servingConsole();
    open();
    await pass(HELLO_TIMEOUT_MS + 1000);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(screen.queryByText(NOTE)).toBeNull();

    await pass(CONSOLE_SLOW_AFTER_MS);
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(screen.queryByText(BROKEN)).toBeNull();

    // The document is there, its code is still on its way.
    load();
    await pass(30000);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(screen.queryByText(BROKEN)).toBeNull();

    await say(HELLO);
    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it("starts over on Try again, without waiting for the end", async () => {
    servingConsole();
    open();
    const first = frame();
    await pass(CONSOLE_SLOW_AFTER_MS + 100);

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));

    expect(frame()).not.toBe(first);
    expect(screen.queryByText(NOTE)).toBeNull();
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
  });

  it("names the slow line, not the installation, when the Console is there and never finishes", async () => {
    servingConsole();
    open();
    load();
    await pass(CONSOLE_LOAD_LIMIT_MS + 2 * HELLO_TIMEOUT_MS);
    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(
      screen.getByText("Omega Console is taking too long to load"),
    ).toBeInTheDocument();
    expect(screen.queryByText(BROKEN)).toBeNull();
  });

  it.each([
    ["a stopped Console", "Bad gateway", 502],
    ["an address without a Console", "Not found", 404],
    ["this site's own page at that address", "<!doctype html>", 200],
  ])("still says so within seconds for %s", async (_name, body, status) => {
    serving(body, status);
    open();
    load();
    await pass(HELLO_TIMEOUT_MS + 100);
    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
  });
});

describe("ConsoleFramePage while the Console's server is busy", () => {
  it("keeps opening while the Console asks its server again", async () => {
    open();
    load();
    await say(HELLO);
    await pass(CONSOLE_KEY_CHECK_TIMEOUT_MS - 5000);
    expect(pageState()).toBe(EMBED_STATUS.checking);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();

    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
  });

  it("asks to reconnect as soon as the Console itself gives up", async () => {
    open();
    load();
    await say(HELLO);
    await pass(CONSOLE_SLOW_AFTER_MS + 100);
    await say({ type: "embed.gate", state: "needs-key", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
    expect(screen.queryByText(NOTE)).toBeNull();
  });
});
