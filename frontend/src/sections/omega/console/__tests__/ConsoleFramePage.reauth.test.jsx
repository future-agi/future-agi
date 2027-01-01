// The Console opens for every session Future AGI itself still accepts, and never
// asks a signed-in person to sign in again. A session that is really over goes
// the way it goes on every other page: renewed without a word, or signed out.
// The page, its hooks, the key minter and the host's axios instance are the
// real ones; only the network below axios is played.
import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import {
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  EXCHANGE,
  PASSWORD,
  REFRESH,
  SESSION,
  STATUS,
  WALL,
  logout,
  rememberSession,
  startServer,
} from "src/sections/omega/shared/__tests__/omegaServer";

import ConsoleFramePage from "../ConsoleFramePage";

vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => false,
  startAuthentication: async () => ({ id: "cred", response: {} }),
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
const ROUTE = "/dashboard/console/memory?tab=facts";

let server;
let location;
function LocationProbe() {
  location = useLocation();
  return null;
}

const renderPage = () => {
  render(
    <HelmetProvider>
      <ThemeProvider theme={createTheme()}>
        <AuthContext.Provider
          value={{ user: { id: "u1" }, authenticated: true, logout }}
        >
          <MemoryRouter initialEntries={[ROUTE]}>
            <LocationProbe />
            <Routes>
              <Route
                path="/dashboard/console/*"
                element={<ConsoleFramePage />}
              />
              <Route path="*" element={<div data-testid="elsewhere" />} />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>
      </ThemeProvider>
    </HelmetProvider>,
  );
};

const frame = () => screen.getByTestId("omega-embed-frame");
const pageState = () => screen.getByTestId("omega-tab-console").dataset.state;
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const listen = () => {
  act(() => fireEvent.load(frame()));
  const posted = [];
  vi.spyOn(frame().contentWindow, "postMessage").mockImplementation((message) =>
    posted.push(message),
  );
  return posted;
};
const post = (data) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin: ORIGIN,
        source: frame().contentWindow,
      }),
    );
    await flush();
    await flush();
  });
const hello = (doc = DOC) =>
  post({ type: "embed.hello", protocol: "omega-embed/1", doc });
const ready = (doc = DOC) => post({ type: "embed.gate", state: "ready", doc });
const keysIn = (posted) => posted.filter((m) => m.type === "embed.key");

const openConsole = async () => {
  renderPage();
  const posted = listen();
  await hello();
  await waitFor(() => expect(keysIn(posted)).toHaveLength(1));
  await ready();
  expect(pageState()).toBe("connected");
  return posted;
};
const expectNoWall = () => {
  expect(document.body).not.toHaveTextContent(WALL);
  expect(screen.queryByRole("dialog")).toBeNull();
};

// The host loads its API contract with the first request; it is large.
beforeAll(loadOpenApiContract, 60_000);

beforeEach(() => {
  logout.mockClear();
  server = startServer();
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("Not found", { status: 404 })),
  );
});

afterEach(() => {
  server.stop();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("a session that still works", () => {
  it("opens the Console at once, and nobody asks how the person signed in", async () => {
    await openConsole();
    expectNoWall();
    expect(server.callsTo(EXCHANGE)).toHaveLength(1);
    expect(server.callsTo(STATUS)).toHaveLength(0);
    expect(logout).not.toHaveBeenCalled();
  });

  it("is renewed without a word when only its access token expired", async () => {
    rememberSession();
    server.session = SESSION.EXPIRED;
    await openConsole();
    expectNoWall();
    expect(server.callsTo(REFRESH)).toHaveLength(1);
    const exchanges = server.callsTo(EXCHANGE);
    expect(exchanges).toHaveLength(2);
    expect(exchanges[1].authorization).toBe("Bearer renewed-access");
    expect(logout).not.toHaveBeenCalled();
    expect(location.pathname).toBe("/dashboard/console/memory");
  });

  it("is renewed the same way under an open Console, which keeps its frame", async () => {
    const posted = await openConsole();
    const element = frame();
    rememberSession();
    server.session = SESSION.EXPIRED;
    await hello();
    await waitFor(() => expect(keysIn(posted)).toHaveLength(2));
    expect(frame()).toBe(element);
    expect(pageState()).toBe("connected");
    expectNoWall();
  });
});

describe("a session that is over", () => {
  // The login page opens by a real navigation, which jsdom only reports.
  beforeEach(() => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    server.session = SESSION.ENDED;
  });
  const expectSignedOut = () => {
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(document.body).not.toHaveTextContent(/still signed in|recent/i);
  };

  it("ends as on any other page, and the sign-in page leads back here", async () => {
    localStorage.setItem("accessToken", "a-revoked-access-token");
    renderPage();
    listen();
    await hello();
    expect(
      await screen.findByText("Your Future AGI session has ended"),
    ).toBeInTheDocument();
    expectSignedOut();

    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    expect(logout).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/auth/jwt/login");
    expect(new URLSearchParams(location.search).get("returnTo")).toBe(ROUTE);
  });

  it("ends the same when its refresh token is refused too", async () => {
    rememberSession();
    renderPage();
    listen();
    await hello();
    await waitFor(() => expect(server.callsTo(REFRESH)).toHaveLength(1));
    await waitFor(expectSignedOut);
  });
});

it("tells a support session that it can't open the Console, and keeps it signed in", async () => {
  rememberSession();
  server.session = SESSION.SUPPORT;
  renderPage();
  listen();
  await hello();
  expect(
    await screen.findByText("A support session can't open Omega Console"),
  ).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();
  expect(server.callsTo(REFRESH)).toHaveLength(0);
  expect(localStorage.getItem("accessToken")).toBe("an-old-access-token");
  expect(logout).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Sign in as yourself" }));
  expect(logout).toHaveBeenCalledTimes(1);
  expect(location.pathname).toBe("/auth/jwt/login");
});

it("keeps a live session that an API older than this app refuses", async () => {
  // No refresh token: an ordinary 401 would end this session at once.
  localStorage.setItem("accessToken", "a-live-access-token");
  server.session = SESSION.OLD_API;
  renderPage();
  listen();
  await hello();
  expect(
    await screen.findByText("Omega Console can't sign you in right now"),
  ).toBeInTheDocument();
  expect(screen.queryByText(WALL)).toBeNull();
  expect(screen.queryByRole("button", { name: "Sign in" })).toBeNull();
  expect(server.callsTo(REFRESH)).toHaveLength(0);
  expect(localStorage.getItem("accessToken")).toBe("a-live-access-token");
  expect(logout).not.toHaveBeenCalled();
});

it("tells a single sign-on session that it can't confirm a command, and asks for nothing", async () => {
  server.session = SESSION.SAML;
  const posted = await openConsole();
  await post({
    type: "embed.reauth",
    protocol: "omega-embed/1",
    doc: DOC,
    request: "00112233445566778899aabbccddeeff",
    reason: "commands.run",
  });
  expect(
    await screen.findByText(/Your organization's single sign-on started/),
  ).toBeInTheDocument();
  expect(screen.queryByLabelText("Password")).toBeNull();
  expect(screen.queryByRole("button", { name: "Confirm" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await waitFor(() =>
    expect(
      posted.filter(({ type }) => type === "embed.reauthed"),
    ).toMatchObject([{ state: "cancelled" }]),
  );
  expect(server.callsTo(PASSWORD)).toHaveLength(0);
  expect(pageState()).toBe("connected");
});

it("still asks for a password or a passkey before the Console runs a command", async () => {
  const posted = await openConsole();
  await post({
    type: "embed.reauth",
    protocol: "omega-embed/1",
    doc: DOC,
    request: "00112233445566778899aabbccddeeff",
    reason: "commands.run",
  });
  fireEvent.change(await screen.findByLabelText("Password"), {
    target: { value: "right" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
  await waitFor(() =>
    expect(
      posted.filter(({ type }) => type === "embed.reauthed"),
    ).toMatchObject([{ state: "done" }]),
  );
  expect(server.callsTo(PASSWORD).map(({ body }) => body)).toEqual([
    { password: "right" },
  ]);
  expect(pageState()).toBe("connected");
});
