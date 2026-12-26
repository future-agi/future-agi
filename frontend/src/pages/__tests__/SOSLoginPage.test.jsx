import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import React, { StrictMode } from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { authProtocols } from "src/components/websocket/open-authenticated-socket";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import SOSLoginPage from "../SOSLoginPage";

// The support session's token for the tab, kept across a reload.
const SS_KEY_SOS_ACCESS_TOKEN = "fiSosAccessToken";

const CODE = "one-time-code-0123456789abcdefghijklmnopqrstu";
const SOS_PATH = `/sos?code=${CODE}`;
const REDEEM_URL = "https://api.example.test/accounts/sos/redeem/";

function answer(status, body) {
  return Promise.resolve({
    ok: status >= 200 && status < 300,
    status,
    json: () => Promise.resolve(body),
  });
}

let seenSearch;
let originalFetch;
function LocationProbe() {
  seenSearch = useLocation().search;
  return null;
}

function renderPage({ path = SOS_PATH, auth, strict = false } = {}) {
  let tree = (
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          path="/sos"
          element={
            <>
              <SOSLoginPage />
              <LocationProbe />
            </>
          }
        />
        <Route path="/dashboard/develop" element={<div />} />
      </Routes>
    </MemoryRouter>
  );
  if (auth) {
    tree = <AuthContext.Provider value={auth}>{tree}</AuthContext.Provider>;
  }
  if (strict) {
    tree = <StrictMode>{tree}</StrictMode>;
  }
  return render(tree);
}

describe("SOSLoginPage", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    seenSearch = undefined;
    originalFetch = globalThis.fetch;
    globalThis.fetch = vi.fn(() => answer(200, { access: "support-access" }));
  });

  afterEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    vi.restoreAllMocks();
    globalThis.fetch = originalFetch;
  });

  it("redeems the code with the browser's cookies and keeps no refresh token", async () => {
    localStorage.setItem("refreshToken", "an-earlier-refresh");
    // The tab was signed in to another account before.
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");

    renderPage();

    await waitFor(() =>
      expect(localStorage.getItem("accessToken")).toBe("support-access"),
    );
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
    const [url, init] = globalThis.fetch.mock.calls[0];
    expect(url).toBe(REDEEM_URL);
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(init.body.get("code")).toBe(CODE);

    expect(localStorage.getItem("sosMode")).toBe("true");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(sessionStorage.getItem(SS_KEY_SOS_ACCESS_TOKEN)).toBe(
      "support-access",
    );
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    // The earlier account is never named: until the support session is read,
    // the offer builder has no account, and sockets wait for one.
    expect(authProtocols("support-access")).toEqual([
      "fi.auth.v1",
      "bearer.support-access",
    ]);
  });

  it("takes the code out of the address before anything else", async () => {
    renderPage();

    await waitFor(() => expect(seenSearch).toBe(""));
    expect(globalThis.fetch.mock.calls[0][1].body.get("code")).toBe(CODE);
  });

  it("posts the code once, also when effects run twice", async () => {
    renderPage({ strict: true });

    await waitFor(() =>
      expect(localStorage.getItem("accessToken")).toBe("support-access"),
    );
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it("reads the support session at once, also in a tab already signed in", async () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");
    const readAtCall = [];
    const initialize = vi.fn(() => {
      readAtCall.push(localStorage.getItem("accessToken"));
    });

    renderPage({
      auth: { user: { id: "previous-user" }, authenticated: true, initialize },
    });

    // The read starts after the support token is stored, so it reads the
    // support session and stores its account id for the waiting sockets.
    await waitFor(() => expect(initialize).toHaveBeenCalledTimes(1));
    expect(readAtCall).toEqual(["support-access"]);
  });

  it("opens the app after the session is read, though that mounts the page anew", async () => {
    // In the app, the signed-in state the read sets mounts the /sos page anew.
    function Remounting() {
      const [generation, setGeneration] = React.useState(0);
      const initialize = React.useCallback(() => {
        setGeneration((g) => g + 1);
        return Promise.resolve();
      }, []);
      return (
        <AuthContext.Provider value={{ initialize }}>
          <SOSLoginPage key={generation} />
        </AuthContext.Provider>
      );
    }
    render(
      <MemoryRouter initialEntries={[SOS_PATH]}>
        <Routes>
          <Route path="/sos" element={<Remounting />} />
          <Route path="/dashboard/develop" element={<div>develop page</div>} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText("develop page")).toBeTruthy();
    expect(globalThis.fetch).toHaveBeenCalledTimes(1);
  });

  it("sends the operator's own sign-in when the tab has one", async () => {
    localStorage.setItem("accessToken", "operator-own-access");

    renderPage();

    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalledTimes(1));
    expect(globalThis.fetch.mock.calls[0][1].body.get("operator_token")).toBe(
      "operator-own-access",
    );
  });

  it("does not send a support session's token as the operator's", async () => {
    localStorage.setItem("accessToken", "an-earlier-support-access");
    localStorage.setItem("sosMode", "true");

    renderPage();

    await waitFor(() => expect(globalThis.fetch).toHaveBeenCalledTimes(1));
    expect(globalThis.fetch.mock.calls[0][1].body.has("operator_token")).toBe(
      false,
    );
  });

  it.each([
    [403, /only for the person who created it/],
    [410, /expired or was already used/],
    [500, /Could not start the support session/],
  ])("shows a %s refusal and stores nothing", async (status, message) => {
    globalThis.fetch = vi.fn(() => answer(status, {}));

    renderPage();

    expect(await screen.findByText(message)).toBeTruthy();
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("sosMode")).toBeNull();
    expect(sessionStorage.getItem(SS_KEY_SOS_ACCESS_TOKEN)).toBeNull();
  });

  it("ignores an old link that carries tokens", async () => {
    renderPage({ path: "/sos?access=support-access&refresh=support-refresh" });

    expect(
      await screen.findByText(/needs an SOS link from the admin/),
    ).toBeTruthy();
    await waitFor(() => expect(seenSearch).toBe(""));
    expect(globalThis.fetch).not.toHaveBeenCalled();
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("refreshToken")).toBeNull();
  });

  it("clears the react-query cache when starting a support session in a signed-in tab", async () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(["previous-account"], { id: "old-user" });
    const clearSpy = vi.spyOn(queryClient, "clear");
    const initialize = vi.fn().mockResolvedValue(undefined);
    globalThis.fetch = vi.fn(() => answer(200, { access: "support-access" }));

    render(
      <QueryClientProvider client={queryClient}>
        <AuthContext.Provider value={{ initialize }}>
          <MemoryRouter initialEntries={[SOS_PATH]}>
            <Routes>
              <Route path="/sos" element={<SOSLoginPage />} />
              <Route path="/dashboard/develop" element={<div />} />
            </Routes>
          </MemoryRouter>
        </AuthContext.Provider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(clearSpy).toHaveBeenCalledTimes(1));
    expect(queryClient.getQueryData(["previous-account"])).toBeUndefined();
  });
});
