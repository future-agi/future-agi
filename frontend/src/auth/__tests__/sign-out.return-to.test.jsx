// Signing out for a new sign-in: the way back has to survive the server's answer
// to the logout. That is a 401 when the access token is too old, and the host's
// axios instance opens the plain sign-in page for any other 401. The provider,
// its logout and the axios instance are the real ones.
import React, { useContext } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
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
import { AuthProvider } from "src/auth/context/jwt/auth-provider";
import { signOutToSignIn } from "src/auth/sign-out";
import axiosInstance, { endpoints } from "src/utils/axios";

const RETURN_TO = "/dashboard/deployments/dep-1?tab=logs#latest";

let app;
function Capture() {
  app = {
    location: useLocation(),
    navigate: useNavigate(),
    auth: useContext(AuthContext),
  };
  return <div data-testid="app">{app.auth.loading ? "loading" : "ready"}</div>;
}

const originalLocation = window.location;
let adapter;
let hardLoads;
let asked;
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  hardLoads = [];
  asked = [];
  const { origin, protocol, host, hostname } = originalLocation;
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      origin,
      protocol,
      host,
      hostname,
      pathname: "/dashboard/deployments/dep-1",
      search: "",
      hash: "",
      replace: (to) => hardLoads.push(to),
      assign: (to) => hardLoads.push(to),
      reload: () => hardLoads.push("reload"),
      get href() {
        return `${origin}/dashboard/deployments/dep-1`;
      },
      set href(to) {
        hardLoads.push(to);
      },
    },
  });
  adapter = axiosInstance.defaults.adapter;
  axiosInstance.defaults.adapter = async (config) => {
    asked.push(config.url);
    const response = {
      status: 401,
      statusText: "",
      headers: {},
      data: { code: "not_authenticated", detail: "Token expired" },
      config,
    };
    throw new AxiosError("refused", "ERR", config, {}, response);
  };
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => {
  axiosInstance.defaults.adapter = adapter;
  Object.defineProperty(window, "location", {
    configurable: true,
    value: originalLocation,
  });
  vi.restoreAllMocks();
});

const open = async () => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AuthProvider>
        <MemoryRouter initialEntries={[RETURN_TO]}>
          <Capture />
        </MemoryRouter>
      </AuthProvider>
    </QueryClientProvider>,
  );
  await waitFor(() =>
    expect(screen.getByTestId("app")).toHaveTextContent("ready"),
  );
  hardLoads.length = 0;
  asked.length = 0;
};

describe("signing out to sign in again", () => {
  it("keeps the way back, with its hash, when the server answers the logout with 401", async () => {
    await open();
    await act(() =>
      signOutToSignIn(app.auth.logout, app.navigate, { returnTo: RETURN_TO }),
    );
    expect(asked).toEqual([endpoints.auth.logout]);
    expect(app.location.pathname).toBe("/auth/jwt/login");
    expect(new URLSearchParams(app.location.search).get("returnTo")).toBe(
      RETURN_TO,
    );
    expect(hardLoads).toEqual([]);
  });

  it("any other request that is refused with 401 still opens the sign-in page", async () => {
    await open();
    await act(() => axiosInstance.get(endpoints.auth.me).catch(() => {}));
    expect(hardLoads).toEqual(["/auth/jwt/login"]);
  });
});
