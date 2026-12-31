// The exchange asks for a recent password or passkey check (401
// omega_reauthentication_required) while the person is still signed in. The
// page, its hooks, the key minter, the step-up and the host's axios instance
// are the real ones; only the network below axios is played.
import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { HelmetProvider } from "react-helmet-async";
import { AxiosError } from "axios";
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
import axiosInstance from "src/utils/axios";

import ConsoleFramePage from "../ConsoleFramePage";

const webauthn = vi.hoisted(() => ({ supported: false }));
vi.mock("@simplewebauthn/browser", () => ({
  browserSupportsWebAuthn: () => webauthn.supported,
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
const NEW_DOC = "m4gLqkrE04O3BMKxGKKPFg";
const TOKEN = "omega_delegate_eyJ.console.sig";
const EXCHANGE = "/accounts/omega/session-exchange/";
const PASSWORD = "/accounts/step-up/password/";
const PASSKEY_OPTIONS = "/accounts/step-up/passkey/options/";
const PASSKEY = "/accounts/step-up/passkey/";
const STATUS = "/accounts/step-up/status/";
const REFRESH = "/accounts/token/refresh/";
const PROVIDER_LOGIN = "/saml2_auth/login/";
const ROUTE = "/dashboard/console/memory?tab=facts";

const refusal = (status, code, message = "Refused") => ({
  status,
  data: { status: false, code, detail: message, message, error: message },
});
const TOO_OLD = refusal(
  401,
  "omega_reauthentication_required",
  "Sign in again to use Omega.",
);
const methods = (value, provider = null) => ({
  status: 200,
  data: {
    sign_in_provider: provider,
    stepped_up: false,
    stepped_up_until: null,
    window_seconds: 600,
    methods: { password: false, passkey: false, sso: true, ...value },
  },
});

// The server: `fresh` says whether the exchange accepts the session.
let server;
let calls;
let adapter;
const answer = (path) => {
  if (path === EXCHANGE) {
    return server.fresh
      ? {
          status: 200,
          data: { accessToken: TOKEN, tokenType: "Bearer", expiresIn: 45 },
        }
      : server.refusal;
  }
  if (path === STATUS) return server.status;
  if (path === REFRESH) return { status: 200, data: { access: "renewed" } };
  if (path === PASSKEY_OPTIONS)
    return { status: 200, data: { challenge: "abc", session_id: "s1" } };
  if (path === PASSWORD || path === PASSKEY) return server.stepUp();
  if (path === PROVIDER_LOGIN) return server.providerLogin;
  return { status: 404, data: {} };
};
const callsTo = (path) => calls.filter((call) => call.path === path);

let location;
function LocationProbe() {
  location = useLocation();
  return null;
}
const logout = vi.fn(async () => {});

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
// An answer the server holds back until it is released.
const heldBack = () => {
  let release;
  const promise = new Promise((resolve) => {
    release = (value) =>
      act(async () => {
        resolve(value);
        await flush();
        await flush();
      });
  });
  return { promise, release };
};
const askForStepUp = () =>
  post({
    type: "embed.reauth",
    protocol: "omega-embed/1",
    doc: DOC,
    request: "00112233445566778899aabbccddeeff",
    reason: "commands.run",
  });
const typePassword = async (value) => {
  fireEvent.change(await screen.findByLabelText("Password"), {
    target: { value },
  });
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
};

// The host loads its API contract with the first request; it is large.
beforeAll(loadOpenApiContract, 60_000);

beforeEach(() => {
  calls = [];
  webauthn.supported = false;
  logout.mockClear();
  server = {
    fresh: false,
    refusal: TOO_OLD,
    status: methods({ password: true }),
    stepUp: () => {
      server.fresh = true;
      return {
        status: 200,
        data: { stepped_up_until: "2030-01-01T00:00:00+00:00" },
      };
    },
  };
  adapter = axiosInstance.defaults.adapter;
  axiosInstance.defaults.adapter = async (config) => {
    const path = new URL(config.url, "http://api.invalid").pathname;
    calls.push({
      path,
      body: config.data ? JSON.parse(config.data) : null,
      query: new URL(config.url, "http://api.invalid").searchParams,
      withCredentials: config.withCredentials,
    });
    const response = {
      headers: {},
      statusText: "",
      config,
      ...(await answer(path)),
    };
    if (response.status < 400) return response;
    throw new AxiosError("refused", "ERR", config, {}, response);
  };
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("Not found", { status: 404 })),
  );
});

afterEach(() => {
  axiosInstance.defaults.adapter = adapter;
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("opening the Console long after the last sign-in", () => {
  it("asks to confirm, never says the session ended, and opens once confirmed", async () => {
    renderPage();
    listen();
    await hello();

    expect(
      await screen.findByText("Confirm it's you to open Omega Console"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/session has ended/i)).toBeNull();
    expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Confirm it's you" }));
    await typePassword("right");
    await waitFor(() => expect(pageState()).toBe("connecting"));
    expect(callsTo(PASSWORD).map((c) => c.body)).toEqual([
      { password: "right" },
    ]);

    const posted = listen();
    await hello(NEW_DOC);
    await waitFor(() => expect(keysIn(posted)).toHaveLength(1));
    await ready(NEW_DOC);
    expect(pageState()).toBe("connected");
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

describe("the sign-in gets too old while the Console is open", () => {
  it("shows the prompt over the page at once, keeps the frame, and hands out keys again without a reload", async () => {
    server.fresh = true;
    const posted = await openConsole();
    const element = frame();

    server.fresh = false;
    await hello();

    expect(await screen.findByRole("dialog")).toBeInTheDocument();
    expect(screen.getByLabelText("Password")).toBeInTheDocument();
    expect(frame()).toBe(element);
    expect(pageState()).toBe("connected");
    expect(window.getComputedStyle(element).visibility).toBe("visible");
    // The Console keeps asking; the server is not asked again.
    const asked = callsTo(EXCHANGE).length;
    await hello();
    expect(callsTo(EXCHANGE)).toHaveLength(asked);
    // The person is still signed in: the Console is never told of a sign-out.
    expect(posted.map((m) => m.type)).not.toContain("embed.key-refused");

    await typePassword("right");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull();
    await hello();
    await waitFor(() => expect(keysIn(posted)).toHaveLength(2));
    expect(keysIn(posted)[1].doc).toBe(DOC);
    expect(frame()).toBe(element);
    expect(pageState()).toBe("connected");
  });

  it("keeps a line with the button when the prompt is closed", async () => {
    server.fresh = true;
    await openConsole();
    server.fresh = false;
    await hello();
    await screen.findByRole("dialog");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByTestId("omega-console-reauth-notice")).toHaveTextContent(
      "Confirm it's you to keep using Omega Console",
    );
    fireEvent.click(screen.getByRole("button", { name: "Confirm it's you" }));
    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
  });

  it("lets the person try again after a wrong password", async () => {
    server.fresh = true;
    await openConsole();
    server.fresh = false;
    const accept = server.stepUp;
    server.stepUp = () => ({
      status: 400,
      data: { error: "No", error_code: "step_up_invalid" },
    });
    await hello();
    await typePassword("wrong");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "We couldn't confirm it's you",
    );
    server.stepUp = accept;
    await typePassword("right");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull();
  });

  it("asks an account without a password for its passkey only", async () => {
    webauthn.supported = true;
    server.fresh = true;
    server.status = methods({ passkey: true });
    await openConsole();
    server.fresh = false;
    await hello();

    fireEvent.click(
      await screen.findByRole("button", { name: "Use a passkey" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(callsTo(PASSKEY)).toHaveLength(1);
    expect(callsTo(PASSWORD)).toHaveLength(0);
    expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull();
  });

  it("goes on after the step-up that the Console itself asked for", async () => {
    server.fresh = true;
    const posted = await openConsole();
    server.fresh = false;
    await hello();
    await screen.findByRole("dialog");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await askForStepUp();
    await typePassword("right");
    await waitFor(() =>
      expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull(),
    );
    await hello();
    await waitFor(() => expect(keysIn(posted)).toHaveLength(2));
  });

  it("opens no second prompt while the Console's own step-up is open", async () => {
    server.fresh = true;
    await openConsole();
    await askForStepUp();
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "Run a command in the Console",
    );
    server.fresh = false;
    await hello();

    expect(
      await screen.findByTestId("omega-console-reauth-notice"),
    ).toBeInTheDocument();
    // Read once for the step-up, once for the line.
    await waitFor(() => expect(callsTo(STATUS)).toHaveLength(2));
    await act(flush);
    // `hidden` also finds a dialog that lies below another one.
    expect(screen.getAllByRole("dialog", { hidden: true })).toHaveLength(1);
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "Run a command in the Console",
    );

    // Cancelled there: the line is enough, no other prompt follows.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(
      screen.getByTestId("omega-console-reauth-notice"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Confirm it's you" }));
    await typePassword("right");
    await waitFor(() =>
      expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull(),
    );
  });

  it("gives way to the step-up that the Console asks for meanwhile", async () => {
    server.fresh = true;
    await openConsole();
    server.fresh = false;
    await hello();
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "Confirm it's you to use Omega Console",
    );

    await askForStepUp();
    await waitFor(() =>
      expect(screen.getAllByRole("dialog", { hidden: true })).toHaveLength(1),
    );
    expect(screen.getByRole("dialog")).toHaveTextContent(
      "Run a command in the Console",
    );
    await typePassword("right");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull();
  });

  it("lets a confirmation go on when the list of methods arrives late", async () => {
    server.fresh = true;
    const status = heldBack();
    server.status = status.promise;
    await openConsole();
    server.fresh = false;
    const checked = heldBack();
    const accept = server.stepUp;
    server.stepUp = () => checked.promise;
    await hello();
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm it's you" }),
    );
    await typePassword("right");
    expect(screen.getByRole("button", { name: "Confirm" })).toBeDisabled();

    await status.release(methods({ password: true }));
    expect(screen.getByRole("button", { name: "Confirm" })).toBeDisabled();
    await checked.release(accept());
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(callsTo(PASSWORD)).toHaveLength(1);
    expect(screen.queryByTestId("omega-console-reauth-notice")).toBeNull();
  });

  it("stays closed when the person closed it before the list of methods arrived", async () => {
    server.fresh = true;
    const status = heldBack();
    server.status = status.promise;
    await openConsole();
    server.fresh = false;
    await hello();
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm it's you" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    await status.release(methods({ password: true }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      screen.getByTestId("omega-console-reauth-notice"),
    ).toBeInTheDocument();
  });

  it("goes on by itself when another tab confirmed the session", async () => {
    server.fresh = true;
    const posted = await openConsole();
    server.fresh = false;
    await hello();
    await screen.findByRole("dialog");

    server.fresh = true;
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await flush();
    });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await hello();
    await waitFor(() => expect(keysIn(posted)).toHaveLength(2));
  });
});

// Most sessions that ended never get here: the host's axios instance opens the
// sign-in page itself. This is the one it renewed and the exchange still refuses.
describe("a renewed session that the exchange still refuses", () => {
  afterEach(() => localStorage.clear());

  it("offers a sign-in that comes back to the Console, and no prompt", async () => {
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("fai_refresh_cookie", "1");
    server.refusal = refusal(401, "authentication_failed");
    renderPage();
    listen();
    await hello();

    expect(
      await screen.findByText("Your Future AGI session has ended"),
    ).toBeInTheDocument();
    expect(callsTo(REFRESH)).toHaveLength(1);
    expect(callsTo(EXCHANGE)).toHaveLength(2);
    expect(callsTo(STATUS)).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(logout).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/auth/jwt/login");
    expect(new URLSearchParams(location.search).get("returnTo")).toBe(ROUTE);
  });
});

describe("a session that the prompt cannot help", () => {
  const ORGANIZATION = "Your organization's sign-in can't open Omega Console";

  it("tells a single sign-on session so, and signs out before the sign-in page that comes back here", async () => {
    server.status = refusal(403, "saml_scoped_session");
    renderPage();
    listen();
    await hello();

    expect(await screen.findByText(ORGANIZATION)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Confirm it's you" }),
    ).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Sign in another way" }),
    );

    expect(logout).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/auth/jwt/login");
    expect(new URLSearchParams(location.search).get("returnTo")).toBe(ROUTE);
  });

  it.each([
    ["single sign-on", refusal(403, "saml_scoped_session"), ORGANIZATION],
    [
      "support",
      refusal(403, "support_session"),
      "A support session can't open Omega Console",
    ],
    ["no method", methods({}), "Sign in again to open Omega Console"],
    [
      "social, no method",
      methods({}, "google"),
      "Sign in again to open Omega Console",
    ],
  ])(
    "closes a prompt opened before the server named the session (%s)",
    async (_name, late, title) => {
      const status = heldBack();
      server.status = status.promise;
      renderPage();
      listen();
      await hello();
      fireEvent.click(
        await screen.findByRole("button", { name: "Confirm it's you" }),
      );
      expect(await screen.findByLabelText("Password")).toBeInTheDocument();

      await status.release(late);
      expect(await screen.findByText(title)).toBeInTheDocument();
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    },
  );

  it("keeps saying so when the list of methods arrives after the useless step-up", async () => {
    const status = heldBack();
    server.status = status.promise;
    server.stepUp = () => ({ status: 200, data: {} });
    renderPage();
    listen();
    await hello();
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm it's you" }),
    );
    await typePassword("right");
    expect(await screen.findByText(ORGANIZATION)).toBeInTheDocument();

    await status.release(methods({ password: true }));
    expect(screen.getByText(ORGANIZATION)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Confirm it's you" }),
    ).toBeNull();
  });

  it("says the same when the step-up passed and the exchange still refuses", async () => {
    server.stepUp = () => ({
      status: 200,
      data: { stepped_up_until: "2030-01-01T00:00:00+00:00" },
    });
    renderPage();
    listen();
    await hello();
    fireEvent.click(
      await screen.findByRole("button", { name: "Confirm it's you" }),
    );
    await typePassword("right");

    expect(await screen.findByText(ORGANIZATION)).toBeInTheDocument();
    expect(screen.queryByText(/couldn't confirm/i)).toBeNull();

    // Coming back to the tab does not offer the same confirmation again.
    const asked = callsTo(EXCHANGE).length;
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await flush();
      await flush();
    });
    await waitFor(() =>
      expect(callsTo(EXCHANGE).length).toBeGreaterThan(asked),
    );
    await act(flush);
    expect(screen.getByText(ORGANIZATION)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Confirm it's you" }),
    ).toBeNull();
  });

  it("tells a support session that only the person's own sign-in opens the Console", async () => {
    server.status = refusal(403, "support_session");
    renderPage();
    listen();
    await hello();

    expect(
      await screen.findByText("A support session can't open Omega Console"),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Sign in as yourself" }),
    );
    expect(logout).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/auth/jwt/login");
  });

  it("opens no prompt over an open Console, and warns that signing in leaves the page", async () => {
    server.fresh = true;
    server.status = refusal(403, "saml_scoped_session");
    await openConsole();
    server.fresh = false;
    await hello();

    await waitFor(() =>
      expect(
        screen.getByTestId("omega-console-reauth-notice"),
      ).toHaveTextContent("copy what you typed first"),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(pageState()).toBe("connected");
  });

  it("offers an account without a password or passkey a new sign-in, and its settings", async () => {
    server.status = methods({});
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    renderPage();
    listen();
    await hello();

    expect(
      await screen.findByText("Sign in again to open Omega Console"),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Open profile settings" }),
    );
    expect(open).toHaveBeenCalledWith(
      "/dashboard/settings/profile-settings",
      "_blank",
      "noopener,noreferrer",
    );
    expect(logout).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Sign in again" }));
    expect(logout).toHaveBeenCalledTimes(1);
    expect(location.pathname).toBe("/auth/jwt/login");
    expect(new URLSearchParams(location.search).get("returnTo")).toBe(ROUTE);
  });
});

describe("a session that began with Google, GitHub or Microsoft", () => {
  const TITLE = "Sign in again to open Omega Console";
  const PROVIDER_URL = "https://provider.invalid/authorize?state=s";
  const realLocation = window.location;
  let left;
  beforeEach(() => {
    left = [];
    server.providerLogin = {
      status: 200,
      data: { status: true, result: { url: PROVIDER_URL } },
    };
    const { origin, protocol, host, hostname, href, pathname } = realLocation;
    Object.defineProperty(window, "location", {
      configurable: true,
      value: {
        ...{ origin, protocol, host, hostname, href, pathname },
        ...{ search: "", hash: "" },
        assign: (to) => left.push(to),
      },
    });
  });
  afterEach(() => {
    Object.defineProperty(window, "location", {
      configurable: true,
      value: realLocation,
    });
    localStorage.clear();
    sessionStorage.clear();
  });
  const showPanel = async () => {
    renderPage();
    listen();
    await hello();
    expect(await screen.findByText(TITLE)).toBeInTheDocument();
  };

  it.each([
    ["google", "Google"],
    ["github", "GitHub"],
    ["microsoft", "Microsoft"],
  ])(
    "takes one click to sign in with %s again and come back here",
    async (provider, name) => {
      server.status = methods({}, provider);
      await showPanel();
      expect(document.body).not.toHaveTextContent(/password|passkey/i);
      const button = screen.getByRole("button", {
        name: `Sign in again with ${name}`,
      });
      fireEvent.click(button);
      fireEvent.click(button);

      await waitFor(() => expect(left).toEqual([PROVIDER_URL]));
      const [started, ...more] = callsTo(PROVIDER_LOGIN);
      expect(more).toHaveLength(0);
      expect(started.query.get("provider")).toBe(provider);
      expect(started.withCredentials).toBe(true);
      expect(logout).toHaveBeenCalledTimes(1);
      expect(localStorage.getItem("redirectUrl")).toBe(ROUTE);
    },
  );

  it("says that the provider opens while its address is on the way, and takes no other click", async () => {
    const address = heldBack();
    const answered = server.providerLogin;
    server.providerLogin = address.promise;
    server.status = methods({ password: true }, "google");
    await showPanel();
    fireEvent.click(
      screen.getByRole("button", { name: "Sign in again with Google" }),
    );

    expect(
      await screen.findByRole("button", { name: "Opening Google…" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Confirm another way" }),
    ).toBeDisabled();
    expect(logout).not.toHaveBeenCalled();
    await address.release(answered);
    await waitFor(() => expect(left).toEqual([PROVIDER_URL]));
  });

  it("opens the sign-in page, which leads back here, when the provider cannot be reached", async () => {
    server.status = methods({}, "google");
    server.providerLogin = refusal(503, "service_unavailable");
    await showPanel();
    fireEvent.click(
      screen.getByRole("button", { name: "Sign in again with Google" }),
    );
    await waitFor(() => expect(location.pathname).toBe("/auth/jwt/login"));
    expect(new URLSearchParams(location.search).get("returnTo")).toBe(ROUTE);
    expect(logout).toHaveBeenCalledTimes(1);
    expect(left).toEqual([]);
  });

  it("goes first with the provider when the account has a password too, and still takes the password", async () => {
    server.status = methods({ password: true }, "google");
    await showPanel();
    expect(
      screen.getByRole("button", { name: "Sign in again with Google" }),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Confirm another way" }),
    );
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "Sign in again with Google",
    );
    await typePassword("right");
    await waitFor(() => expect(pageState()).toBe("connecting"));
    expect(logout).not.toHaveBeenCalled();
  });

  it("cannot be cancelled once the provider is opening", async () => {
    const address = heldBack();
    const answered = server.providerLogin;
    server.providerLogin = address.promise;
    server.status = methods({ password: true }, "google");
    await showPanel();
    fireEvent.click(
      screen.getByRole("button", { name: "Confirm another way" }),
    );
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toBeEnabled();
    fireEvent.click(
      within(dialog).getByRole("button", {
        name: "Sign in again with Google",
      }),
    );

    const cancel = within(dialog).getByRole("button", { name: "Cancel" });
    await waitFor(() => expect(cancel).toBeDisabled());
    fireEvent.click(cancel);
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(screen.getByRole("dialog")).toHaveTextContent("Opening Google…");
    await address.release(answered);
    await waitFor(() => expect(left).toEqual([PROVIDER_URL]));
  });

  it("runs a command with a passkey added while the Console waits, without leaving it", async () => {
    webauthn.supported = true;
    server.fresh = true;
    server.status = methods({}, "google");
    const open = vi.spyOn(window, "open").mockImplementation(() => null);
    const posted = await openConsole();
    const element = frame();
    await askForStepUp();

    const dialog = await screen.findByRole("dialog");
    await waitFor(() =>
      expect(dialog).toHaveTextContent("You sign in with Google"),
    );
    expect(within(dialog).queryByLabelText("Password")).toBeNull();
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Open profile settings" }),
    );
    expect(open).toHaveBeenCalledTimes(1);

    server.status = methods({ passkey: true }, "google");
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      await flush();
    });
    fireEvent.click(
      await screen.findByRole("button", { name: "Use a passkey" }),
    );
    await waitFor(() =>
      expect(posted.filter((m) => m.type === "embed.reauthed")).toEqual([
        expect.objectContaining({ state: "done", token: TOKEN }),
      ]),
    );
    expect(callsTo(PASSKEY)).toHaveLength(1);
    expect(callsTo(PASSWORD)).toHaveLength(0);
    expect(callsTo(PROVIDER_LOGIN)).toHaveLength(0);
    expect(logout).not.toHaveBeenCalled();
    expect(frame()).toBe(element);
  });

  it("opens no prompt over an open Console, and warns before it leaves the page", async () => {
    server.fresh = true;
    server.status = methods({ password: true }, "google");
    await openConsole();
    server.fresh = false;
    await hello();

    const button = await screen.findByRole("button", {
      name: "Sign in again with Google",
    });
    expect(screen.getByTestId("omega-console-reauth-notice")).toHaveTextContent(
      "copy what you typed first",
    );
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(pageState()).toBe("connected");
    fireEvent.click(button);
    await waitFor(() => expect(left).toEqual([PROVIDER_URL]));
  });

  it("keeps a single sign-on session on its own way", async () => {
    server.status = refusal(403, "saml_scoped_session");
    renderPage();
    listen();
    await hello();
    expect(
      await screen.findByText(
        "Your organization's sign-in can't open Omega Console",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Sign in again/ })).toBeNull();
  });
});
