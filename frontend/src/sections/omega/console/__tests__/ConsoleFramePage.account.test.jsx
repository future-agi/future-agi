// The host half of the Console's Account section: embed.account.request is
// answered with embed.account (the signed-in name and email, display only),
// and embed.host-page target "logout" runs this page's own sign-out.
import React from "react";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ConsoleFramePage from "../ConsoleFramePage";

const h = vi.hoisted(() => ({
  switchWorkspace: null,
  fetchAll: null,
  orgRole: null,
  auth: { user: null, authenticated: false },
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => h.auth,
  useAuthContext: () => h.auth,
}));
vi.mock("../console-chrome-link", () => ({
  useConsoleChrome: () => ({ frameShown: false, setFrameShown: () => {} }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    orgLevel: null,
    currentOrganizationRole: h.orgRole,
  }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({
    wsLevel: null,
    currentWorkspaceRole: "workspace_admin",
    currentWorkspaceId: "ws-a",
    switchWorkspace: h.switchWorkspace,
  }),
}));
vi.mock("src/api/workspaces/list", async (importOriginal) => ({
  ...(await importOriginal()),
  fetchAllWorkspaces: (...args) => h.fetchAll(...args),
}));

const ORIGIN = window.location.origin;
const DOC = "AAECAwQFBgcICQoLDA0ODw";
const HELLO = { type: "embed.hello", protocol: "omega-embed/1", doc: DOC };
const TOKEN = "omega_delegate_eyJ.console.sig";
const LIST = [
  { id: "ws-a", name: "alpha", display_name: "Alpha" },
  { id: "ws-b", name: "beta", display_name: "" },
  { id: "ws-c", name: "gamma", display_name: "Gamma" },
];

let currentLocation;
function LocationProbe() {
  currentLocation = useLocation();
  return null;
}

const renderPage = (path = "/dashboard/console/agents/a1") => {
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter initialEntries={[path]}>
          <LocationProbe />
          <Routes>
            <Route
              path="/dashboard/console/*"
              element={
                <ConsoleFramePage
                  mintAssertion={vi.fn(async () => ({
                    token: TOKEN,
                    expiresAt: 0,
                  }))}
                />
              }
            />
            <Route path="*" element={<div data-testid="future-agi-page" />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </HelmetProvider>,
  );
  act(() => fireEvent.load(frame()));
};
const frame = () => screen.getByTestId("omega-embed-frame");
const spyOnFrame = () => {
  const posted = [];
  vi.spyOn(frame().contentWindow, "postMessage").mockImplementation(
    (message, targetOrigin) => posted.push({ message, targetOrigin }),
  );
  return posted;
};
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
const GATE_READY = { type: "embed.gate", state: "ready", doc: DOC };
const connect = async () => {
  const posted = spyOnFrame();
  await post(HELLO);
  await post(GATE_READY);
  return posted;
};
// Several messages in one turn, the way the Console sends its asks 1-2 ms
// after its gate says ready: the page has not re-rendered in between, so it
// has not yet marked the frame connected when the asks arrive.
const postTogether = (...messages) =>
  act(async () => {
    for (const data of messages)
      window.dispatchEvent(
        new MessageEvent("message", {
          data,
          origin: ORIGIN,
          source: frame().contentWindow,
        }),
      );
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

const REQUEST = { type: "embed.account.request", version: 1 };
const LOGOUT = { type: "embed.host-page", version: 1, target: "logout" };
const accountReplies = (posted) =>
  posted.filter(({ message }) => message.type === "embed.account");
const signedIn = (user) => {
  h.auth = { authenticated: true, user, logout: vi.fn(async () => {}) };
};

beforeEach(() => {
  h.orgRole = null;
  h.switchWorkspace = vi.fn(async () => {});
  h.fetchAll = vi.fn(async () => LIST);
  signedIn({ name: "Sam Rivera", email: "sam@example.com" });
});
afterEach(() => vi.restoreAllMocks());

describe("Console frame: account section", () => {
  it("answers the Console's account ask with the signed-in name and email, to the Console's origin only", async () => {
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    expect(accountReplies(posted)).toEqual([
      {
        message: {
          type: "embed.account",
          version: 1,
          name: "Sam Rivera",
          email: "sam@example.com",
        },
        targetOrigin: ORIGIN,
      },
    ]);
  });

  it("falls back to the email's local part and never sends null", async () => {
    signedIn({ name: null, email: "kai@example.com" });
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    expect(accountReplies(posted)[0].message).toEqual({
      type: "embed.account",
      version: 1,
      name: "kai",
      email: "kai@example.com",
    });
  });

  it("keeps the name within the contract's bound and sends an empty email when there is none", async () => {
    signedIn({ name: "x".repeat(250), email: undefined });
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    const answer = accountReplies(posted)[0].message;
    expect(answer.name).toHaveLength(200);
    expect(answer.email).toBe("");
  });

  it("answers an ask sent right after the gate says ready, before the page marks the frame connected", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await postTogether(GATE_READY, REQUEST);

    expect(accountReplies(posted)).toEqual([
      {
        message: {
          type: "embed.account",
          version: 1,
          name: "Sam Rivera",
          email: "sam@example.com",
        },
        targetOrigin: ORIGIN,
      },
    ]);
  });

  it("answers asks sent before the handshake only once the gate says ready, and once", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(REQUEST);
    await post(HELLO);
    await post(REQUEST);
    // Before the gate says ready the frame gets no answer.
    expect(accountReplies(posted)).toEqual([]);

    await post(GATE_READY);

    expect(accountReplies(posted).map(({ message }) => message)).toEqual([
      {
        type: "embed.account",
        version: 1,
        name: "Sam Rivera",
        email: "sam@example.com",
      },
    ]);
  });

  it("keeps no ask from another origin, another window or of another shape for after the gate", async () => {
    renderPage();
    const posted = spyOnFrame();
    await post(HELLO);

    await post(REQUEST, { origin: "http://127.0.0.1:4192" });
    await post(REQUEST, { source: window });
    await post({ ...REQUEST, version: 2 });
    await post({ ...REQUEST, email: "a@b.c" });
    await post(GATE_READY);

    expect(accountReplies(posted)).toEqual([]);
  });

  it("ignores account asks that are not exactly one from the keyed frame", async () => {
    renderPage();
    const posted = await connect();
    await post(REQUEST, { origin: "http://127.0.0.1:4192" });
    await post(REQUEST, { source: window });
    await post({ ...REQUEST, version: 2 });
    await post({ ...REQUEST, email: "a@b.c" });
    await post({ type: "embed.account.request" });
    expect(accountReplies(posted)).toEqual([]);
  });

  it("says nothing when nobody is signed in", async () => {
    h.auth = { user: null, authenticated: false };
    renderPage();
    const posted = await connect();

    await post(REQUEST);

    expect(accountReplies(posted)).toEqual([]);
  });
});

describe("Console frame: log out from the Console's account section", () => {
  it("signs out the way the account menu does and lands on the sign-in page", async () => {
    renderPage();
    await connect();

    await post(LOGOUT);

    expect(h.auth.logout).toHaveBeenCalledTimes(1);
    expect(currentLocation.pathname).toBe("/auth/jwt/login");
  });

  it("ignores log-out requests that are not from the keyed frame", async () => {
    renderPage();
    await post(LOGOUT);
    await connect();
    await post(LOGOUT, { origin: "http://127.0.0.1:4192" });
    await post(LOGOUT, { source: window });
    await post({ ...LOGOUT, target: "Logout" });
    await post({ ...LOGOUT, path: "/auth/jwt/login" });

    expect(h.auth.logout).not.toHaveBeenCalled();
    expect(currentLocation.pathname).toBe("/dashboard/console/agents/a1");
  });
});
