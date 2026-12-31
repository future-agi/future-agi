// UI contract for the Console page when a sign-in proxy session expires:
// - while connected, shows a non-shrinking warning banner above the frame with
//   the shared wording and a manual Reload page button while keeping the frame
//   visible and usable below;
// - while not connected (connecting, checking, timeout including browser
//   causes, needs-key, refused), shows no banner and swaps the gate panel's
//   wording and action to the shared sign-in wording and Reload page button;
// - when the health check returns LIVE, hides the banner or restores the
//   panel's own words and working button without restarting the frame;
// - while the Console also asks the person to confirm it's them (or to sign in
//   to Future AGI again), the sign-in message goes first and alone: a
//   confirmation cannot pass the proxy, and its dialog would cover Reload page.
import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  DIAGNOSIS,
  EMBED_STATUS,
  HELLO_TIMEOUT_MS,
} from "src/sections/omega/embed";
import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
  resetSignInProbe,
} from "src/sections/omega/shared";
import { resetConsoleInboxForTests } from "src/sections/omega/shell/console-inbox";
import { resetConsoleAccessForTests } from "src/sections/omega/shell/omega-access";

import ConsoleFramePage from "../ConsoleFramePage";
import { ASK_AGAIN_MS } from "../console-answer";
import { CONSOLE_SLOW_AFTER_MS } from "../console-config";
import {
  CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID,
  consoleExpiredSignInCopy,
} from "../console-copy";
import { AssertionMintError, MINT_STATE } from "../session-assertion";
import { CONFIRM_DELAY_MS, POLL_INTERVAL_MS } from "../useConsoleSignInExpired";

vi.mock("src/sections/omega/embed/reauth-stepup", async (importOriginal) => ({
  ...(await importOriginal()),
  readStepUpMethods: async () => ({ password: true, passkey: false }),
}));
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

const ORIGIN = window.location.origin;
const DOC = "AAECAwQFBgcICQoLDA0ODw";
const HELLO = { type: "embed.hello", protocol: "omega-embed/1", doc: DOC };
const TOKEN = "omega_delegate_eyJ.console.sig";
const LOCAL_CONSOLE_SRC = "http://127.0.0.1:43211/omega/console/?embed=1";

const opaqueRedirect = () => ({
  type: "opaqueredirect",
  status: 0,
  ok: false,
  headers: new Headers(),
});

const liveHealthz = () =>
  new Response(JSON.stringify({ live: true }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });

const originalLocation = Object.getOwnPropertyDescriptor(window, "location");
const originalPermissions = Object.getOwnPropertyDescriptor(
  navigator,
  "permissions",
);

const stubReload = () => {
  const current = window.location;
  const reload = vi.fn();
  Object.defineProperty(window, "location", {
    configurable: true,
    writable: true,
    value: {
      href: current.href,
      origin: current.origin,
      protocol: current.protocol,
      host: current.host,
      hostname: current.hostname,
      port: current.port,
      pathname: current.pathname,
      search: current.search,
      hash: current.hash,
      assign: current.assign?.bind(current) ?? vi.fn(),
      replace: current.replace?.bind(current) ?? vi.fn(),
      reload,
      toString: () => current.href,
    },
  });
  return reload;
};

let healthzResponder = liveHealthz;
let otherResponder = () => new Response("Not found", { status: 404 });

const renderPage = ({
  src,
  mintAssertion = vi.fn(async () => ({ token: TOKEN, expiresAt: 0 })),
} = {}) =>
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={["/dashboard/console"]}>
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={
                <ConsoleFramePage src={src} mintAssertion={mintAssertion} />
              }
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );

const frame = () => screen.getByTestId("omega-embed-frame");
const pageState = () => screen.getByTestId("omega-tab-console").dataset.state;
const loadFrame = () => act(() => fireEvent.load(frame()));
const pass = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
const say = (data, origin = ORIGIN) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin,
        source: frame().contentWindow,
      }),
    );
    await vi.advanceTimersByTimeAsync(0);
  });
const connect = async () => {
  loadFrame();
  vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(() => {});
  await say(HELLO);
  await say({ type: "embed.gate", state: "ready", doc: DOC });
  expect(pageState()).toBe(EMBED_STATUS.connected);
};
const triggerResume = () =>
  act(async () => {
    window.dispatchEvent(new Event("focus"));
    await vi.advanceTimersByTimeAsync(0);
  });

const expectNoStandardFailureCopy = () => {
  expect(screen.queryByText(/isn't reachable/i)).toBeNull();
  expect(screen.queryByText(/taking too long/i)).toBeNull();
  expect(screen.queryByText(/taking longer than usual/i)).toBeNull();
  expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();
};

beforeEach(() => {
  vi.useFakeTimers();
  healthzResponder = liveHealthz;
  otherResponder = () => new Response("Not found", { status: 404 });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url, init) => {
      if (url === "/omega/api/healthz" && init?.redirect === "manual") {
        return healthzResponder();
      }
      return otherResponder(url, init);
    }),
  );
});

afterEach(() => {
  act(() => {
    resetConsoleInboxForTests();
    resetConsoleAccessForTests();
  });
  resetSignInProbe();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  if (originalLocation) {
    Object.defineProperty(window, "location", originalLocation);
  }
  if (originalPermissions) {
    Object.defineProperty(navigator, "permissions", originalPermissions);
  } else {
    delete navigator.permissions;
  }
  vi.restoreAllMocks();
});

describe("ConsoleFrame sign-in expired UI", () => {
  it("shows a non-shrinking warning banner above the visible connected frame, reloads only on click, and clears on LIVE without restarting the frame", async () => {
    const reload = stubReload();
    renderPage();
    await pass(0);
    await connect();
    const connectedFrame = frame();

    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
    expect(window.getComputedStyle(connectedFrame).visibility).toBe("visible");

    // Sign-in expires while the Console is open: first EXPIRED arms the 2 s
    // confirmation and shows nothing yet; second EXPIRED shows the banner.
    healthzResponder = opaqueRedirect;
    await pass(POLL_INTERVAL_MS);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    await pass(CONFIRM_DELAY_MS);
    const column = screen.getByTestId("omega-tab-console");
    const banner = screen.getByTestId("omega-console-sign-in-expired");
    const surface = screen.getByTestId("omega-embedded-surface");
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });

    expect(banner).toHaveTextContent(SIGN_IN_EXPIRED_TITLE);
    expect(banner).toHaveTextContent(SIGN_IN_EXPIRED_DESCRIPTION);
    expect(banner).toContainElement(reloadButton);
    expect(reloadButton).toHaveAttribute(
      "data-testid",
      CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID,
    );
    expect(screen.queryByTestId("omega-embed-gate")).toBeNull();

    // Layout contract: banner stands as a direct flex-shrink: 0 child of the
    // frame column directly above the minHeight: 0 surface, leaving the frame
    // visible below it.
    expect(banner.parentElement).toBe(column);
    expect(banner).toHaveStyle({ flexShrink: "0" });
    expect(surface.parentElement).toBe(column);
    expect(surface).toHaveStyle({ minHeight: "0" });
    const children = Array.from(column.children);
    expect(children.indexOf(banner)).toBeLessThan(children.indexOf(surface));

    expect(frame()).toBe(connectedFrame);
    expect(window.getComputedStyle(frame()).visibility).toBe("visible");

    // No automatic reload without an explicit click.
    await pass(POLL_INTERVAL_MS);
    expect(reload).not.toHaveBeenCalled();

    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    // Returning to LIVE removes the banner without restarting the frame.
    healthzResponder = liveHealthz;
    await triggerResume();
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
    expect(frame()).toBe(connectedFrame);
    expect(pageState()).toBe(EMBED_STATUS.connected);
    expect(window.getComputedStyle(frame()).visibility).toBe("visible");
  });

  it("shows no banner during a waiting state (connecting), keeps the spinner and omits slow wording, and restores normal waiting copy on LIVE without restarting", async () => {
    const reload = stubReload();
    healthzResponder = opaqueRedirect;
    otherResponder = () =>
      new Response(JSON.stringify({ build: "0123456789ab" }), { status: 200 });

    renderPage();
    const initialFrame = frame();
    await pass(0);
    await pass(CONFIRM_DELAY_MS);

    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    const gate = screen.getByTestId("omega-embed-gate");
    expect(gate).toHaveAttribute("data-state", EMBED_STATUS.connecting);
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.getByTestId("omega-embed-gate-note")).toHaveTextContent(
      SIGN_IN_EXPIRED_TITLE,
    );
    expect(screen.queryByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeNull();
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });
    expect(gate).toContainElement(reloadButton);
    expectNoStandardFailureCopy();

    // Even past CONSOLE_SLOW_AFTER_MS, "taking longer than usual" and
    // "Try again" stay absent while expired.
    await pass(CONSOLE_SLOW_AFTER_MS);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.getByTestId("omega-embed-gate-note")).toHaveTextContent(
      SIGN_IN_EXPIRED_TITLE,
    );
    expect(screen.queryByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeNull();
    expectNoStandardFailureCopy();

    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    // Returning to LIVE restores normal slow waiting wording and Try again
    // without restarting the frame.
    healthzResponder = liveHealthz;
    await triggerResume();
    expect(frame()).toBe(initialFrame);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
    expect(
      screen.queryByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeNull();
    expect(
      screen.getByText("This is taking longer than usual."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  it("shows no banner during checking (hello answered, no gate yet), keeps the opening spinner and omits slow wording, and restores normal copy on LIVE without restarting", async () => {
    const reload = stubReload();
    healthzResponder = opaqueRedirect;

    renderPage();
    loadFrame();
    const initialFrame = frame();
    vi.spyOn(initialFrame.contentWindow, "postMessage").mockImplementation(
      () => {},
    );
    await pass(0);
    await say(HELLO);
    await pass(CONFIRM_DELAY_MS);

    expect(pageState()).toBe(EMBED_STATUS.checking);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    const gate = screen.getByTestId("omega-embed-gate");
    expect(gate).toHaveAttribute("data-state", EMBED_STATUS.checking);
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.getByTestId("omega-embed-gate-note")).toHaveTextContent(
      SIGN_IN_EXPIRED_TITLE,
    );
    expect(screen.queryByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeNull();
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });
    expect(gate).toContainElement(reloadButton);
    expectNoStandardFailureCopy();

    // Even past CONSOLE_SLOW_AFTER_MS while still checking the key, slow copy
    // and Try again stay absent while expired.
    await pass(CONSOLE_SLOW_AFTER_MS);
    expect(pageState()).toBe(EMBED_STATUS.checking);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.getByTestId("omega-embed-gate-note")).toHaveTextContent(
      SIGN_IN_EXPIRED_TITLE,
    );
    expect(screen.queryByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeNull();
    expectNoStandardFailureCopy();

    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    // Returning to LIVE restores normal waiting copy without restarting.
    healthzResponder = liveHealthz;
    await triggerResume();
    expect(frame()).toBe(initialFrame);
    expect(pageState()).toBe(EMBED_STATUS.checking);
    expect(screen.getByText("Opening Omega Console…")).toBeInTheDocument();
    expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
    expect(
      screen.queryByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeNull();
    expect(
      screen.getByText("This is taking longer than usual."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  it("replaces timeout panel copy and button with sign-in wording and no banner, and restores Try again on LIVE without restarting", async () => {
    const reload = stubReload();
    healthzResponder = opaqueRedirect;

    renderPage();
    loadFrame();
    const initialFrame = frame();
    await pass(0);
    await pass(HELLO_TIMEOUT_MS + ASK_AGAIN_MS + 100);

    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    const gate = screen.getByTestId("omega-embed-gate");
    expect(gate).toHaveAttribute("data-state", EMBED_STATUS.timeout);
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });
    expect(gate).toContainElement(reloadButton);
    expectNoStandardFailureCopy();

    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    // LIVE restores normal unreachable copy without restarting the frame, and
    // Try again works again.
    healthzResponder = liveHealthz;
    await triggerResume();
    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(frame()).toBe(initialFrame);
    expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
    expect(
      screen.queryByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeNull();
    expect(
      screen.getByText("Omega Console isn't reachable from this deployment"),
    ).toBeInTheDocument();

    const tryAgain = screen.getByRole("button", { name: "Try again" });
    fireEvent.click(tryAgain);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(frame()).not.toBe(initialFrame);
  });

  it("overrides a browser-cause timeout diagnosis while expired and restores it on LIVE without restarting", async () => {
    const reload = stubReload();
    healthzResponder = opaqueRedirect;
    Object.defineProperty(navigator, "permissions", {
      configurable: true,
      value: {
        query: vi.fn(async () => ({ state: "denied" })),
      },
    });

    renderPage({ src: LOCAL_CONSOLE_SRC });
    const initialFrame = frame();
    await pass(0);
    await pass(HELLO_TIMEOUT_MS + 100);

    expect(pageState()).toBe(EMBED_STATUS.timeout);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    const gate = screen.getByTestId("omega-embed-gate");
    expect(gate).toHaveAttribute("data-cause", DIAGNOSIS.localNetworkDenied);
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });
    expect(gate).toContainElement(reloadButton);
    expect(screen.queryByText(/browser blocked/i)).toBeNull();
    expectNoStandardFailureCopy();

    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    healthzResponder = liveHealthz;
    await triggerResume();
    expect(frame()).toBe(initialFrame);
    expect(
      screen.getByText("Your browser blocked the local connection"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
    expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
  });

  it("replaces needsKey panel copy (including mint failures) and button while expired, and restores Reconnect on LIVE without restarting", async () => {
    const reload = stubReload();
    healthzResponder = opaqueRedirect;
    const mintAssertion = vi.fn(async () => {
      throw new AssertionMintError({ state: MINT_STATE.UNAVAILABLE });
    });

    renderPage({ mintAssertion });
    loadFrame();
    const initialFrame = frame();
    vi.spyOn(initialFrame.contentWindow, "postMessage").mockImplementation(
      () => {},
    );
    await pass(0);
    await say(HELLO);
    await pass(0);
    await pass(CONFIRM_DELAY_MS);

    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    const gate = screen.getByTestId("omega-embed-gate");
    expect(gate).toHaveAttribute("data-state", EMBED_STATUS.needsKey);
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });
    expect(gate).toContainElement(reloadButton);
    expect(screen.queryByText(/can't sign you in/i)).toBeNull();
    expect(screen.queryByText(/needs to reconnect/i)).toBeNull();
    expectNoStandardFailureCopy();

    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    healthzResponder = liveHealthz;
    await triggerResume();
    expect(pageState()).toBe(EMBED_STATUS.needsKey);
    expect(frame()).toBe(initialFrame);
    expect(
      screen.getByText("Omega Console can't sign you in right now"),
    ).toBeInTheDocument();
    expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
    expect(
      screen.queryByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeNull();

    const reconnectButton = screen.getByRole("button", { name: "Reconnect" });
    fireEvent.click(reconnectButton);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(frame()).not.toBe(initialFrame);
  });

  it("replaces refused panel copy and button while expired, and restores Reconnect on LIVE without restarting", async () => {
    const reload = stubReload();
    renderPage();
    await pass(0);
    await connect();

    // Sign-in expires and the Console refuses its key: status transition to
    // refused triggers a check immediately without waiting for the 60 s poll.
    healthzResponder = opaqueRedirect;
    await say({ type: "embed.gate", state: "refused", doc: DOC });
    await pass(0);
    const refusedFrame = frame();
    await pass(CONFIRM_DELAY_MS);

    expect(pageState()).toBe(EMBED_STATUS.refused);
    expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();

    const gate = screen.getByTestId("omega-embed-gate");
    expect(gate).toHaveAttribute("data-state", EMBED_STATUS.refused);
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    const reloadButton = screen.getByRole("button", {
      name: SIGN_IN_EXPIRED_ACTION,
    });
    expect(gate).toContainElement(reloadButton);
    expect(screen.queryByText("Your Omega Console session ended")).toBeNull();
    expectNoStandardFailureCopy();

    expect(reload).not.toHaveBeenCalled();
    fireEvent.click(reloadButton);
    expect(reload).toHaveBeenCalledTimes(1);

    healthzResponder = liveHealthz;
    await triggerResume();
    expect(pageState()).toBe(EMBED_STATUS.refused);
    expect(frame()).toBe(refusedFrame);
    expect(
      screen.getByText("Your Omega Console session ended"),
    ).toBeInTheDocument();
    expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
    expect(
      screen.queryByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeNull();

    const reconnectButton = screen.getByRole("button", { name: "Reconnect" });
    fireEvent.click(reconnectButton);
    expect(pageState()).toBe(EMBED_STATUS.connecting);
    expect(frame()).not.toBe(refusedFrame);
  });

  describe("while the Console also asks for a confirmation", () => {
    const CONFIRM_ACTION = "Confirm it's you";
    const CONFIRM_TITLE = "Confirm it's you to open Omega Console";
    const refuse = (state) => async () => {
      throw new AssertionMintError({ state });
    };
    const expectOnlySignInMessage = () => {
      expect(
        screen.getAllByText(new RegExp(SIGN_IN_EXPIRED_TITLE)),
      ).toHaveLength(1);
      // `hidden` also finds what an open dialog hides from the page.
      expect(screen.queryByRole("dialog", { hidden: true })).toBeNull();
      expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull();
      expect(screen.queryByTestId("omega-console-reauth")).toBeNull();
      expect(screen.queryByText(/confirm it's you/i)).toBeNull();
      expectNoStandardFailureCopy();
    };
    const openThenAskToConfirm = async (mintAssertion) => {
      await connect();
      mintAssertion.mockImplementation(refuse(MINT_STATE.REAUTH));
      await say(HELLO);
      await pass(0);
      expect(pageState()).toBe(EMBED_STATUS.connected);
    };

    it("replaces the confirm panel and its open dialog, and brings both back on LIVE", async () => {
      const reload = stubReload();
      renderPage({ mintAssertion: vi.fn(refuse(MINT_STATE.REAUTH)) });
      loadFrame();
      const initialFrame = frame();
      vi.spyOn(initialFrame.contentWindow, "postMessage").mockImplementation(
        () => {},
      );
      await pass(0);
      await say(HELLO);
      await pass(0);
      expect(pageState()).toBe(EMBED_STATUS.needsKey);
      expect(screen.getByText(CONFIRM_TITLE)).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: CONFIRM_ACTION }));
      expect(screen.getByRole("dialog")).toBeInTheDocument();

      healthzResponder = opaqueRedirect;
      await pass(POLL_INTERVAL_MS + CONFIRM_DELAY_MS);
      expect(pageState()).toBe(EMBED_STATUS.needsKey);
      expectOnlySignInMessage();
      expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
      expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
      fireEvent.click(
        screen.getByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
      );
      expect(reload).toHaveBeenCalledTimes(1);

      healthzResponder = liveHealthz;
      await triggerResume();
      expect(screen.queryByText(SIGN_IN_EXPIRED_TITLE)).toBeNull();
      expect(screen.getByText(CONFIRM_TITLE)).toBeInTheDocument();
      expect(screen.getByTestId("omega-console-reauth")).toBeInTheDocument();
      expect(screen.getByRole("dialog")).toBeInTheDocument();
      expect(frame()).toBe(initialFrame);
      expect(reload).toHaveBeenCalledTimes(1);
    });

    it("shows only the banner over an open Console that waits for a confirmation, and brings the prompt back on LIVE", async () => {
      const reload = stubReload();
      const mintAssertion = vi.fn(async () => ({ token: TOKEN, expiresAt: 0 }));
      renderPage({ mintAssertion });
      await pass(0);
      await openThenAskToConfirm(mintAssertion);
      const connectedFrame = frame();
      expect(screen.getByRole("dialog")).toBeInTheDocument();
      expect(
        screen.getByTestId("omega-console-reauth-notice"),
      ).toBeInTheDocument();

      healthzResponder = opaqueRedirect;
      await pass(POLL_INTERVAL_MS + CONFIRM_DELAY_MS);
      expect(
        screen.getByTestId("omega-console-sign-in-expired"),
      ).toBeInTheDocument();
      expectOnlySignInMessage();
      expect(frame()).toBe(connectedFrame);
      expect(window.getComputedStyle(frame()).visibility).toBe("visible");
      expect(reload).not.toHaveBeenCalled();
      fireEvent.click(
        screen.getByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
      );
      expect(reload).toHaveBeenCalledTimes(1);

      healthzResponder = liveHealthz;
      await triggerResume();
      expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
      expect(
        screen.getByTestId("omega-console-reauth-notice"),
      ).toBeInTheDocument();
      expect(screen.getByRole("dialog")).toBeInTheDocument();
      expect(frame()).toBe(connectedFrame);
      expect(pageState()).toBe(EMBED_STATUS.connected);
    });

    it("holds back a prompt that is first needed after the sign-in expired", async () => {
      const mintAssertion = vi.fn(async () => ({ token: TOKEN, expiresAt: 0 }));
      renderPage({ mintAssertion });
      await pass(0);
      await connect();
      healthzResponder = opaqueRedirect;
      await pass(POLL_INTERVAL_MS + CONFIRM_DELAY_MS);

      mintAssertion.mockImplementation(refuse(MINT_STATE.REAUTH));
      await say(HELLO);
      await pass(0);
      expect(mintAssertion).toHaveBeenCalledTimes(2);
      expect(
        screen.getByTestId("omega-console-sign-in-expired"),
      ).toBeInTheDocument();
      expectOnlySignInMessage();

      healthzResponder = liveHealthz;
      await triggerResume();
      expect(screen.queryByTestId("omega-console-sign-in-expired")).toBeNull();
      expect(screen.getByRole("dialog")).toBeInTheDocument();
    });

    it("offers Reload page, not Sign in, while a signed-out panel's site sign-in has expired", async () => {
      healthzResponder = opaqueRedirect;
      renderPage({ mintAssertion: vi.fn(refuse(MINT_STATE.SIGNED_OUT)) });
      loadFrame();
      vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(
        () => {},
      );
      await pass(0);
      await say(HELLO);
      await pass(CONFIRM_DELAY_MS);
      expect(pageState()).toBe(EMBED_STATUS.needsKey);
      expectOnlySignInMessage();
      expect(
        screen.getByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
      ).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();

      healthzResponder = liveHealthz;
      await triggerResume();
      expect(
        screen.getByText("Your Future AGI session has ended"),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Sign in" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
      ).toBeNull();
    });
  });

  it("overrides every diagnosis cause (including all browser causes) and omits slow in consoleExpiredSignInCopy", () => {
    const onReload = vi.fn();
    const expiredCopy = consoleExpiredSignInCopy({ onReload });

    expect(expiredCopy.slow).toBeUndefined();
    expect(expiredCopy.waitingNote).toBe(SIGN_IN_EXPIRED_TITLE);
    for (const cause of [
      DIAGNOSIS.localNetworkDenied,
      DIAGNOSIS.localNetworkPrompt,
      DIAGNOSIS.safari,
      DIAGNOSIS.brave,
      DIAGNOSIS.tooSlow,
      DIAGNOSIS.framingBlocked,
      DIAGNOSIS.notRunning,
      DIAGNOSIS.noResponse,
      undefined,
    ]) {
      expect(expiredCopy.diagnosis(cause)).toEqual({
        title: SIGN_IN_EXPIRED_TITLE,
        body: SIGN_IN_EXPIRED_DESCRIPTION,
      });
    }
    expect(expiredCopy.action(EMBED_STATUS.timeout)).toEqual({
      label: SIGN_IN_EXPIRED_ACTION,
      onClick: onReload,
      testId: CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID,
    });
  });
});
