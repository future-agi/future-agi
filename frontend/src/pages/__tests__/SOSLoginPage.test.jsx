import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { authProtocols } from "src/components/websocket/open-authenticated-socket";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import SOSLoginPage from "../SOSLoginPage";

const SOS_PATH = "/sos?code=support-code";

const renderAt = (path) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <SOSLoginPage />
    </MemoryRouter>,
  );

const redeemsTo = (fetchMock, access) =>
  fetchMock.mockResolvedValue({
    ok: true,
    json: async () => ({ access, refresh: null }),
  });

describe("SOSLoginPage", () => {
  let fetchMock;
  let replaceStateSpy;

  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    replaceStateSpy = vi.spyOn(window.history, "replaceState");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    replaceStateSpy.mockRestore();
    localStorage.clear();
    sessionStorage.clear();
  });

  it("stores the support session and names no earlier account in socket offers", async () => {
    // The tab was signed in to another account before.
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");
    redeemsTo(fetchMock, "support-access");

    renderAt(SOS_PATH);

    await waitFor(() =>
      expect(localStorage.getItem("accessToken")).toBe("support-access"),
    );
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    // The earlier account is never named: until the support session is read,
    // the offer builder has no account, and sockets wait for one.
    expect(authProtocols("support-access")).toEqual([
      "fi.auth.v1",
      "bearer.support-access",
    ]);
  });

  it("reads the support session at once, also in a tab already signed in", async () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");
    redeemsTo(fetchMock, "support-access");
    const readAtCall = [];
    const initialize = vi.fn(() => {
      readAtCall.push(localStorage.getItem("accessToken"));
    });

    render(
      <AuthContext.Provider
        value={{
          user: { id: "previous-user" },
          authenticated: true,
          initialize,
        }}
      >
        <MemoryRouter initialEntries={[SOS_PATH]}>
          <SOSLoginPage />
        </MemoryRouter>
      </AuthContext.Provider>,
    );

    // The read starts after the support tokens are stored, so it reads the
    // support session and stores its account id for the waiting sockets.
    await waitFor(() => expect(initialize).toHaveBeenCalledTimes(1));
    expect(readAtCall).toEqual(["support-access"]);
  });

  it("redeems ?code= with credentials, stores the access token and scrubs the URL", async () => {
    localStorage.setItem("refreshToken", "stale-refresh");
    redeemsTo(fetchMock, "access-token-1");

    const view = renderAt("/sos?code=one-time-code");

    await waitFor(() =>
      expect(localStorage.getItem("accessToken")).toBe("access-token-1"),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("https://api.example.test/accounts/handoff/redeem/");
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(JSON.parse(init.body)).toEqual({
      code: "one-time-code",
      kind: "sos",
    });
    expect(localStorage.getItem("sosMode")).toBe("true");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(replaceStateSpy).toHaveBeenCalledWith({}, "", "/sos");
    expect(
      await screen.findByText("Page will refresh automatically..."),
    ).toBeInTheDocument();
    view.unmount();
  });

  it("shows an error and calls nothing when the code is missing", async () => {
    renderAt("/sos");

    expect(
      await screen.findByText("Missing SOS handoff code."),
    ).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(localStorage.getItem("accessToken")).toBeNull();
  });

  it("shows an error and stores nothing when the redeem is refused", async () => {
    fetchMock.mockResolvedValue({ ok: false, json: async () => ({}) });

    renderAt("/sos?code=used-code");

    expect(
      await screen.findByText("SOS handoff code was rejected or expired."),
    ).toBeInTheDocument();
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("sosMode")).toBeNull();
    expect(replaceStateSpy).not.toHaveBeenCalled();
  });
});
