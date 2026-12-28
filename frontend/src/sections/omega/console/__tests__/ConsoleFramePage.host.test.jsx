// The Console page's host parts (CP F-HOST): batched keys (P7), telemetry to
// Sentry (P8), the viewer's panel (P10), the Inbox count (P15), the Console
// on its own origin (P6), and the Hub and remix landings.
import React from "react";
import { Buffer } from "node:buffer";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { EMBED_STATUS } from "src/sections/omega/embed";
import {
  STALE_AFTER_MS,
  readConsoleInbox,
  resetConsoleInboxForTests,
} from "src/sections/omega/shell/console-inbox";
import { resetConsoleAccessForTests } from "src/sections/omega/shell/omega-access";

import ConsoleFramePage from "../ConsoleFramePage";
import {
  AssertionMintError,
  MINT_STATE,
  VIEWER_REFUSAL_CODE,
} from "../session-assertion";

const sentry = vi.hoisted(() => ({
  captureEvent: vi.fn(),
  addBreadcrumb: vi.fn(),
  startInactiveSpan: vi.fn(() => ({ end: () => {} })),
}));
vi.mock("@sentry/react", () => sentry);
vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({ frameShown: false, setFrameShown: () => {} }),
}));
const levels = vi.hoisted(() => ({ org: null, ws: null }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: levels.org }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ wsLevel: levels.ws, currentWorkspaceId: "ws-a" }),
}));

const ORIGIN = window.location.origin;
// The Console names its document in every hello and gate and uses only a key
// that echoes it; the Console frame requires it (requireDoc).
const DOC = "AAECAwQFBgcICQoLDA0ODw";
const HELLO = { type: "embed.hello", protocol: "omega-embed/1", doc: DOC };
const keys = (n) => Array.from({ length: n }, (_, i) => `omega_delegate_k${i}`);
const batchMint = () =>
  vi.fn(async ({ count = 1 } = {}) => ({
    token: keys(count)[0],
    tokens: keys(count),
    expiresAt: 0,
  }));

let currentLocation;
function LocationProbe() {
  currentLocation = useLocation();
  return null;
}

const renderPage = ({
  path = "/dashboard/console",
  src,
  mintAssertion,
} = {}) => {
  const mint = mintAssertion || batchMint();
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={[path]}>
          <LocationProbe />
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={<ConsoleFramePage src={src} mintAssertion={mint} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );
  // These are post-load protocol fixtures, not lifecycle-ordering cases.
  const element = screen.queryByTestId("omega-embed-frame");
  if (element) act(() => fireEvent.load(element));
  return mint;
};

const frame = () => screen.getByTestId("omega-embed-frame");
const spyOnFrame = () => {
  const posted = [];
  vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(
    (message, targetOrigin) => posted.push({ message, targetOrigin }),
  );
  return posted;
};
const post = (data, origin = ORIGIN) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin,
        source: frame().contentWindow,
      }),
    );
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

beforeEach(() => {
  Object.assign(levels, { org: null, ws: null });
  Object.values(sentry).forEach((fn) => fn.mockClear?.());
});

afterEach(() => {
  act(() => {
    resetConsoleInboxForTests();
    resetConsoleAccessForTests();
  });
  delete window.__FUTURE_AGI_CONFIG__;
  vi.restoreAllMocks();
});

describe("Console page: batched keys (CP P7)", () => {
  it("answers the Console's opening hello (want 4) with one mint and four keys", async () => {
    const mint = renderPage();
    const posted = spyOnFrame();
    await post({ ...HELLO, build: "r9-2803ad68", want: 4 });
    expect(mint).toHaveBeenCalledTimes(1);
    expect(mint).toHaveBeenCalledWith({ count: 4 });
    expect(posted.slice(0, 4).map((p) => p.message)).toEqual([
      { type: "embed.key", token: keys(4)[0], left: 3, doc: DOC },
      { type: "embed.key", token: keys(4)[1], left: 2, doc: DOC },
      { type: "embed.key", token: keys(4)[2], left: 1, doc: DOC },
      { type: "embed.key", token: keys(4)[3], doc: DOC },
    ]);
    expect(posted.every((p) => p.targetOrigin === ORIGIN)).toBe(true);
  });
});

describe("Console page: health reports and the Inbox (CP P8, P15)", () => {
  it("forwards an error report to Sentry and a badge to the title and the switcher's store", async () => {
    renderPage();
    spyOnFrame();
    await post(HELLO);
    await post({
      type: "embed.telemetry",
      kind: "error",
      name: "render",
      routeTemplate: "/agents/:agentId",
      release: "r9-2803ad68",
      code: "render_error",
      requestId: "req_6f1c2b9e0a7d4c3b8e5f",
      message: "TypeError: x is undefined",
    });
    expect(sentry.captureEvent).toHaveBeenCalledTimes(1);
    const [event] = sentry.captureEvent.mock.calls[0];
    expect(event.tags.product).toBe("omega-console");
    expect(JSON.stringify(event)).not.toContain("TypeError");

    await post({ type: "embed.badge", inbox: 2 });
    expect(readConsoleInbox()).toBe(2);
    await waitFor(() => expect(document.title).toBe("(2) Omega Console"));
    await post({ type: "embed.badge", inbox: 0 });
    await waitFor(() => expect(document.title).toBe("Omega Console"));
  });

  it("writes the count to the title in a tab that draws nothing, as one behind another tab", async () => {
    renderPage();
    spyOnFrame();
    await post(HELLO);
    await post({ type: "embed.gate", state: "ready", doc: DOC });
    await waitFor(() => expect(document.title).toBe("Omega Console"));
    // A browser runs no animation frame in such a tab.
    const frames = vi
      .spyOn(window, "requestAnimationFrame")
      .mockImplementation(() => 1);
    try {
      await post({ type: "embed.badge", inbox: 2 });
      expect(document.title).toBe("(2) Omega Console");
      await post({ type: "embed.badge", inbox: 0 });
      expect(document.title).toBe("Omega Console");
    } finally {
      frames.mockRestore();
    }
  });

  it("keeps the count in the title while the Console is open, and counts the ten minutes from leaving it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      renderPage();
      spyOnFrame();
      await post(HELLO);
      await post({ type: "embed.gate", state: "ready", doc: DOC });
      // One request waits, and nothing changes for an hour: one report.
      await post({ type: "embed.badge", inbox: 1 });
      await waitFor(() => expect(document.title).toBe("(1) Omega Console"));
      act(() => vi.advanceTimersByTime(6 * STALE_AFTER_MS));
      expect(readConsoleInbox()).toBe(1);
      await waitFor(() => expect(document.title).toBe("(1) Omega Console"));

      cleanup();
      act(() => vi.advanceTimersByTime(STALE_AFTER_MS - 1000));
      expect(readConsoleInbox()).toBe(1);
      act(() => vi.advanceTimersByTime(1000));
      expect(readConsoleInbox()).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("Console page: viewer (CP P10)", () => {
  it("shows a viewer the panel and creates no frame, so nothing is minted", () => {
    Object.assign(levels, { org: 3, ws: 1 });
    const mint = renderPage();
    expect(screen.getByTestId("omega-console-viewer")).toBeInTheDocument();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();
    expect(
      screen.getByText("Viewers can't use Omega Console"),
    ).toBeInTheDocument();
    expect(mint).not.toHaveBeenCalled();
  });

  it("checks again once, and opens the Console when the role has changed", async () => {
    Object.assign(levels, { org: 3, ws: 1 });
    const mint = vi.fn(async () => {
      throw new AssertionMintError({
        state: MINT_STATE.VIEWER,
        status: 403,
        code: VIEWER_REFUSAL_CODE,
      });
    });
    renderPage({ mintAssertion: mint });
    await userEvent.click(screen.getByRole("button", { name: "Check again" }));
    expect(
      await screen.findByText("You're still a viewer in this workspace."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();

    mint.mockImplementation(async () => ({
      token: keys(1)[0],
      tokens: keys(1),
    }));
    await userEvent.click(screen.getByRole("button", { name: "Check again" }));
    expect(await screen.findByTestId("omega-embed-frame")).toBeInTheDocument();
    expect(mint).toHaveBeenCalledTimes(2);
  });

  it("reads any 403 on Check again as still not admitted, and only no answer as couldn't check", async () => {
    Object.assign(levels, { org: 1, ws: 1 });
    // What the live stack answers a viewer: the workspace write guard's
    // plain permission_denied, before the exchange's own viewer reason.
    const mint = vi.fn(async () => {
      throw new AssertionMintError({
        state: MINT_STATE.REFUSED,
        status: 403,
        code: "permission_denied",
      });
    });
    renderPage({ mintAssertion: mint });
    await userEvent.click(screen.getByRole("button", { name: "Check again" }));
    expect(
      await screen.findByText("You're still a viewer in this workspace."),
    ).toBeInTheDocument();

    mint.mockImplementation(async () => {
      throw new AssertionMintError({
        state: MINT_STATE.UNAVAILABLE,
        status: 503,
        code: null,
      });
    });
    await userEvent.click(screen.getByRole("button", { name: "Check again" }));
    expect(
      await screen.findByText(
        "Future AGI couldn't check your access just now. Try again in a moment.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();
  });

  it("swaps the frame for the panel when the exchange refuses a viewer", async () => {
    const mint = vi.fn(async () => {
      throw new AssertionMintError({
        state: MINT_STATE.VIEWER,
        status: 403,
        code: VIEWER_REFUSAL_CODE,
      });
    });
    renderPage({ mintAssertion: mint });
    spyOnFrame();
    await post(HELLO);
    expect(
      await screen.findByTestId("omega-console-viewer"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();
  });
});

describe("Console page: operator (OME-4107)", () => {
  const refusal = (state) => async () => {
    throw new AssertionMintError({ state });
  };
  const checkAgain = () =>
    userEvent.click(screen.getByRole("button", { name: "Check again" }));

  it.each([
    ["the workspace role", { org: 3, ws: 2 }],
    ["the organization role", { org: 2, ws: 3 }],
    ["both roles", { org: 2, ws: 2 }],
  ])("calls an operator by %s an operator, and creates no frame", (_, held) => {
    Object.assign(levels, held);
    const mint = renderPage();
    expect(screen.getByTestId("omega-console-operator")).toBeInTheDocument();
    expect(
      screen.getByText("Operators can't use Omega Console"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/viewer/i)).toBeNull();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();
    expect(mint).not.toHaveBeenCalled();
  });

  it("stays with an operator on Check again, and opens the Console for a member", async () => {
    Object.assign(levels, { org: 3, ws: 2 });
    const mint = vi.fn(refusal(MINT_STATE.OPERATOR));
    renderPage({ mintAssertion: mint });
    await checkAgain();
    expect(
      await screen.findByText("Your role in this workspace is still Operator."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();

    mint.mockImplementation(async () => ({
      token: keys(1)[0],
      tokens: keys(1),
    }));
    await checkAgain();
    expect(await screen.findByTestId("omega-embed-frame")).toBeInTheDocument();
  });

  it("swaps the frame for the operator's panel when the key is an operator's", async () => {
    // Levels say member: the role was changed after the page had loaded.
    Object.assign(levels, { org: 3, ws: 3 });
    renderPage({ mintAssertion: vi.fn(refusal(MINT_STATE.OPERATOR)) });
    spyOnFrame();
    await post(HELLO);
    expect(
      await screen.findByTestId("omega-console-operator"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("omega-embed-frame")).toBeNull();
  });

  it("changes its words when Check again finds the other closed role", async () => {
    Object.assign(levels, { org: 3, ws: 1 });
    const mint = vi.fn(refusal(MINT_STATE.OPERATOR));
    renderPage({ mintAssertion: mint });
    expect(screen.getByTestId("omega-console-viewer")).toBeInTheDocument();
    await checkAgain();
    expect(
      await screen.findByTestId("omega-console-operator"),
    ).toBeInTheDocument();

    mint.mockImplementation(refusal(MINT_STATE.VIEWER));
    await checkAgain();
    expect(
      await screen.findByTestId("omega-console-viewer"),
    ).toBeInTheDocument();
  });

  it.each([
    ["viewer", { org: 3, ws: 1 }, MINT_STATE.VIEWER],
    ["operator", { org: 3, ws: 2 }, MINT_STATE.OPERATOR],
  ])(
    "does not hold a %s to a refusal the levels had said already",
    async (name, held, state) => {
      Object.assign(levels, held);
      renderPage({ mintAssertion: vi.fn(refusal(state)) });
      await checkAgain();
      expect(await screen.findByText(/\bstill\b/)).toBeInTheDocument();
      cleanup();
      // Later the levels load again with the new role.
      Object.assign(levels, { org: 3, ws: 3 });
      renderPage();
      expect(screen.queryByTestId(`omega-console-${name}`)).toBeNull();
      expect(screen.getByTestId("omega-embed-frame")).toBeInTheDocument();
    },
  );
});

describe("Console page: the Console on its own origin (CP P6)", () => {
  const CONSOLE = "http://127.0.0.1:43211";

  it("sandboxes the frame and speaks only with the Console origin", async () => {
    renderPage({ src: `${CONSOLE}/omega/console/?embed=1` });
    const element = frame();
    expect(element.getAttribute("sandbox")).toContain("allow-same-origin");
    expect(element.getAttribute("sandbox")).not.toContain(
      "allow-top-navigation",
    );
    expect(element.getAttribute("allow")).toContain("clipboard-write");
    expect(screen.getByTestId("omega-tab-console").dataset.frameOrigin).toBe(
      "console",
    );
    const posted = spyOnFrame();
    // A hello in the right window from this page's own origin is not the Console.
    await post(HELLO, ORIGIN);
    expect(posted).toEqual([]);
    await post(HELLO, CONSOLE);
    expect(posted[0].targetOrigin).toBe(CONSOLE);
    // Only the Console's own word, from its own origin, confirms the key.
    await post({ type: "embed.gate", state: "ready", doc: DOC }, ORIGIN);
    expect(screen.getByTestId("omega-tab-console").dataset.state).toBe(
      EMBED_STATUS.checking,
    );
    await post({ type: "embed.gate", state: "ready", doc: DOC }, CONSOLE);
    expect(screen.getByTestId("omega-tab-console").dataset.state).toBe(
      EMBED_STATUS.connected,
    );
  });

  it("reads the Console origin from the runtime config", () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_OMEGA_CONSOLE_URL: `${CONSOLE}/omega/console/?embed=1`,
    };
    renderPage();
    expect(frame().getAttribute("src")).toBe(
      `${CONSOLE}/omega/console/?embed=1`,
    );
  });
});

describe("Console page: landings", () => {
  const TOKEN = `rpl_v1.${Buffer.from('{"c":"c1","s":"s1","exp":1}').toString(
    "base64url",
  )}.${"B".repeat(43)}`;

  it("opens a Hub template's import route when the handoff is on", async () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_HUB_CONSOLE: "1" };
    renderPage({
      path: "/dashboard/console?hub=futureagi%2Fsupport-triage%401.2.0",
    });
    await waitFor(() =>
      expect(currentLocation.pathname).toBe(
        "/dashboard/console/templates/import",
      ),
    );
    expect(frame().getAttribute("src")).toBe(
      `${ORIGIN}/omega/console/?embed=1#/templates/import?hub=futureagi%2Fsupport-triage%401.2.0`,
    );
  });

  it("drops the Hub reference when the handoff is off", async () => {
    renderPage({
      path: "/dashboard/console?hub=futureagi%2Fsupport-triage%401.2.0",
    });
    await waitFor(() => expect(currentLocation.search).toBe(""));
    expect(frame().getAttribute("src")).toBe(
      `${ORIGIN}/omega/console/?embed=1`,
    );
  });

  it("hands a remix link to the Console only when remix is on", async () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE_REMIX: "true" };
    const first = renderPage({ path: `/dashboard/console/remix/${TOKEN}` });
    expect(first).toBeDefined();
    expect(frame().getAttribute("src")).toBe(
      `${ORIGIN}/omega/console/?embed=1#/remix/${TOKEN}`,
    );
  });

  it("lands a remix link on the Console home while remix is off", async () => {
    renderPage({ path: `/dashboard/console/remix/${TOKEN}` });
    await waitFor(() =>
      expect(currentLocation.pathname).toBe("/dashboard/console"),
    );
    expect(frame().getAttribute("src")).not.toContain("rpl_v1");
  });
});
