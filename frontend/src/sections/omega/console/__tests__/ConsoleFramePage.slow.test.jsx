// A slow line and a restarting server are a wait, not a broken installation.
import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMBED_STATUS, HELLO_TIMEOUT_MS } from "src/sections/omega/embed";

import ConsoleFramePage from "../ConsoleFramePage";
import {
  LOADED_WELL_MS,
  RETURN_CHECK_MS,
} from "src/sections/omega/embed/use-embed-session";
import {
  ASK_AGAIN_MS,
  CONSOLE_EMPTY_LIMIT_MS,
  CONSOLE_LOAD_LIMIT_MS,
} from "../console-answer";
import {
  CONSOLE_KEY_CHECK_TIMEOUT_MS,
  CONSOLE_SLOW_AFTER_MS,
} from "../console-config";
import { MINT_BACKOFF_MS } from "../use-console-key";

vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({ frameShown: false, setFrameShown: () => {} }),
}));
vi.mock("../useConsoleSignInExpired", () => ({
  useConsoleSignInExpired: () => ({ expired: false }),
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

const open = (
  mintAssertion = vi.fn(async () => ({
    token: "omega_delegate_eyJ.console.sig",
    expiresAt: 0,
  })),
) => {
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
const FOLDER = `${window.location.origin}/omega/console/`;
const CONSOLE_PAGE = `<script src="${FOLDER}assets/console-1.js"></script><div id="root"></div>`;
// The frame's load event, with what a browser would hold in the frame then.
const load = (page = CONSOLE_PAGE) =>
  act(() => {
    Object.defineProperty(frame(), "contentDocument", {
      configurable: true,
      value: new DOMParser().parseFromString(page, "text/html"),
    });
    fireEvent.load(frame());
  });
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
    load(body);
    await pass(HELLO_TIMEOUT_MS + ASK_AGAIN_MS + 100);
    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
  });

  it("loads the frame once more by itself when the Console restarted as it loaded, and opens", async () => {
    servingConsole();
    open();
    const first = frame();
    load("<h1>502 Bad Gateway</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    expect(frame()).not.toBe(first);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(screen.queryByText(BROKEN)).toBeNull();

    load();
    await say(HELLO);
    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
  });

  it("loads the frame once more by itself when a cut connection gave no load event, and keeps saying that it takes longer", async () => {
    servingConsole();
    open();
    const first = frame();
    await pass(CONSOLE_EMPTY_LIMIT_MS);
    expect(frame()).toBe(first);
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    await pass(HELLO_TIMEOUT_MS);
    const second = frame();
    expect(second).not.toBe(first);
    // To the person it is still the same wait.
    expect(screen.getByText(NOTE)).toBeInTheDocument();
    expect(screen.queryByText(BROKEN)).toBeNull();

    // A page that is only slow is not loaded a third time.
    await pass(CONSOLE_LOAD_LIMIT_MS - 2 * HELLO_TIMEOUT_MS);
    expect(frame()).toBe(second);
    expect(pageState()).toBe(EMBED_STATUS.connecting);

    load();
    await say(HELLO);
    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
  });

  // The Console says hello, breaks as a whole page, and only then does the
  // frame's load event come.
  const sayHelloAndBreak = async (round, state) => {
    // Every load is a new document.
    const doc = `${DOC.slice(0, -2)}${round}w`;
    await say({ ...HELLO, doc });
    await pass(100);
    if (state) await say({ type: "embed.gate", state, doc });
    load(
      `${CONSOLE_PAGE.replace("</div>", '<main role="alert">Something went wrong</main></div>')}`,
    );
    await pass(HELLO_TIMEOUT_MS + 100);
  };

  it.each([["ready"], [undefined]])(
    "does not load a Console without end that says hello and then breaks (gate: %s)",
    async (state) => {
      servingConsole();
      open();
      const frames = new Set([frame()]);
      for (let round = 0; round < 6; round += 1) {
        await sayHelloAndBreak(round, state);
        frames.add(frame());
      }
      expect(frames.size).toBe(2);
      expect(
        screen.getByText("Omega Console is taking too long to load"),
      ).toBeInTheDocument();
    },
  );

  it("may load the frame once more again after the Console has worked for a minute", async () => {
    servingConsole();
    open();
    load("<h1>502 Bad Gateway</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    const second = frame();
    load();
    await say(HELLO);
    await say({ type: "embed.gate", state: "ready", doc: DOC });
    await pass(LOADED_WELL_MS);
    // The frame reloads in place while the Console restarts again.
    load("<h1>502 Bad Gateway</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    expect(frame()).not.toBe(second);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
  });

  it("opens by itself when a stopped Console is back, and asks rarely until then", async () => {
    serving("Bad gateway", 502);
    open();
    load("Bad gateway");
    await pass(HELLO_TIMEOUT_MS + ASK_AGAIN_MS + 100);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
    const stopped = frame();
    fetch.mockClear();
    await pass(4 * RETURN_CHECK_MS + 2000);
    expect(frame()).toBe(stopped);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
    // Each time once, and once more after the bad answer.
    expect(fetch).toHaveBeenCalledTimes(8);

    servingConsole();
    await pass(RETURN_CHECK_MS);
    expect(frame()).not.toBe(stopped);
    expect(screen.queryByText(BROKEN)).toBeNull();
    load();
    await say(HELLO);
    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
  });

  it("looks at once when the browser is online again", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    );
    open();
    load("");
    await pass(HELLO_TIMEOUT_MS + ASK_AGAIN_MS + 100);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
    const offline = frame();
    servingConsole();
    window.dispatchEvent(new Event("online"));
    await pass(0);
    expect(frame()).not.toBe(offline);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
  });

  it("leaves a Console that may not be shown here alone after one more load", async () => {
    servingConsole();
    open();
    load("<h1>Blocked</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    load("<h1>Blocked</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    const blocked = frame();
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
    await pass(10 * RETURN_CHECK_MS);
    expect(frame()).toBe(blocked);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();
  });

  it("loads the frame once more only once, and again after the person's own Try again", async () => {
    servingConsole();
    open();
    load("<h1>Blocked</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    const second = frame();
    load("<h1>Blocked</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    expect(frame()).toBe(second);
    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(screen.getByText(BROKEN)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    const third = frame();
    load("<h1>Blocked</h1>");
    await pass(HELLO_TIMEOUT_MS + 100);
    expect(frame()).not.toBe(third);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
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

  it("keeps Reconnect when a key was still on its way as the Console gave up", async () => {
    let giveKey;
    open(
      vi
        .fn(
          () =>
            new Promise((resolve) => {
              giveKey = () =>
                resolve({ token: "omega_delegate_eyJ.late.sig", expiresAt: 0 });
            }),
        )
        .mockResolvedValueOnce({
          token: "omega_delegate_eyJ.console.sig",
          expiresAt: 0,
        }),
    );
    load();
    await say(HELLO);
    await pass(100);
    expect(pageState()).toBe(EMBED_STATUS.checking);
    // It asks for another key, as it does before each new try.
    await say({ ...HELLO, want: 2 });
    await say({ type: "embed.gate", state: "needs-key", doc: DOC });
    expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
    giveKey();
    await pass(100);
    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
    // The Console may still say that this key works.
    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
  });

  // The Console asks for its first key while Future AGI has none to give.
  const sayNoKeyYet = async () => {
    open(
      vi
        .fn(async () => ({
          token: "omega_delegate_eyJ.console.sig",
          expiresAt: 0,
        }))
        .mockRejectedValueOnce(new Error("the server is starting")),
    );
    load();
    await say(HELLO);
    await pass(100);
    await say({ type: "embed.gate", state: "needs-key", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(
      screen.getByText("Omega Console can't sign you in right now"),
    ).toBeInTheDocument();
    await pass(MINT_BACKOFF_MS[0]);
    await say(HELLO);
  };

  it("says that it is opening once the first key comes late, not that the person has to reconnect", async () => {
    await sayNoKeyYet();
    expect(pageState()).toBe(EMBED_STATUS.checking);
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.queryByText("Omega Console needs to reconnect")).toBeNull();

    // Its first read fails for a while, and it asks again with another key.
    await pass(15000);
    await say({ ...HELLO, want: 2 });
    expect(pageState()).toBe(EMBED_STATUS.checking);
    expect(screen.getByText(NOTE)).toBeInTheDocument();

    await say({ type: "embed.gate", state: "ready", doc: DOC });
    expect(pageState()).toBe(EMBED_STATUS.connected);
  });

  it("asks to reconnect when the Console says nothing after a late first key", async () => {
    await sayNoKeyYet();
    await pass(CONSOLE_KEY_CHECK_TIMEOUT_MS + 100);
    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
  });

  it("asks to reconnect when the Console gives up on a late first key", async () => {
    await sayNoKeyYet();
    await say({ type: "embed.gate", state: "needs-key", doc: DOC });
    await say({ ...HELLO, want: 2 });
    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(screen.getByRole("button", { name: "Reconnect" })).toBeVisible();
  });
});
