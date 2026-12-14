import React from "react";
import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test",
}));

import { AuthContext } from "src/auth/context/jwt/auth-context";
import { authProtocols } from "src/components/websocket/open-authenticated-socket";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import SOSLoginPage from "../SOSLoginPage";

const SOS_PATH = "/sos?access=support-access&refresh=support-refresh";

describe("SOSLoginPage", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  afterEach(() => {
    localStorage.clear();
    sessionStorage.clear();
  });

  it("stores the support session and names no earlier account in socket offers", () => {
    // The tab was signed in to another account before.
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");

    render(
      <MemoryRouter initialEntries={[SOS_PATH]}>
        <SOSLoginPage />
      </MemoryRouter>,
    );

    expect(localStorage.getItem("accessToken")).toBe("support-access");
    expect(sessionStorage.getItem(SS_KEY_USER_ID)).toBeNull();
    // The earlier account is never named: until the support session is read,
    // the offer builder has no account, and sockets wait for one.
    expect(authProtocols("support-access")).toEqual([
      "fi.auth.v1",
      "bearer.support-access",
    ]);
  });

  it("reads the support session at once, also in a tab already signed in", () => {
    sessionStorage.setItem(SS_KEY_USER_ID, "previous-user");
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
    expect(initialize).toHaveBeenCalledTimes(1);
    expect(readAtCall).toEqual(["support-access"]);
  });
});
