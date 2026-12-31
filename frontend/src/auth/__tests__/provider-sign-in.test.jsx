// One click signs in with the provider again. The provider component, its logout
// and the host's axios instance are the real ones; only the network is played.
import React, { useContext } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { AxiosError } from "axios";
import { afterEach, beforeAll, beforeEach, expect, it } from "vitest";

import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { AuthProvider } from "src/auth/context/jwt/auth-provider";
import { hasPendingProviderSignIn } from "src/auth/last-auth-method";
import { signInAgainWith } from "src/auth/provider-sign-in";
import axiosInstance from "src/utils/axios";

const RETURN_TO = "/dashboard/console/memory?tab=facts";
const PROVIDER_URL = "https://provider.invalid/authorize?state=s";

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
let events;
let login;
beforeAll(loadOpenApiContract, 60_000);
beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  events = [];
  login = {
    status: 200,
    data: { status: true, result: { url: PROVIDER_URL } },
  };
  const { origin, protocol, host, hostname } = originalLocation;
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      ...{ origin, protocol, host, hostname, href: `${origin}/dashboard` },
      ...{ pathname: "/dashboard/console/memory", search: "", hash: "" },
      assign: (to) =>
        events.push(["leave", to, localStorage.getItem("redirectUrl")]),
    },
  });
  adapter = axiosInstance.defaults.adapter;
  axiosInstance.defaults.adapter = async (config) => {
    const { pathname } = new URL(config.url, "http://api.invalid");
    events.push(["ask", pathname]);
    const answers = {
      "/saml2_auth/login/": login,
      "/accounts/logout/": { status: 200, data: {} },
    };
    const response = {
      headers: {},
      statusText: "",
      config,
      ...(answers[pathname] ?? { status: 404, data: {} }),
    };
    if (response.status < 400) return response;
    throw new AxiosError("refused", "ERR", config, {}, response);
  };
});
afterEach(() => {
  axiosInstance.defaults.adapter = adapter;
  Object.defineProperty(window, "location", {
    configurable: true,
    value: originalLocation,
  });
  localStorage.clear();
  sessionStorage.clear();
});

const start = async (provider) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[RETURN_TO]}>
        <AuthProvider>
          <Capture />
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await waitFor(() =>
    expect(screen.getByTestId("app")).toHaveTextContent("ready"),
  );
  events = [];
  // Left by an earlier page: it must not steer this sign-in.
  localStorage.setItem("redirectUrl", "/dashboard/elsewhere");
  await act(() =>
    signInAgainWith(provider, {
      logout: app.auth.logout,
      navigate: app.navigate,
      returnTo: RETURN_TO,
    }),
  );
};

it("asks for the address, signs out, and leaves with the way back stored", async () => {
  await start("google");
  expect(events).toEqual([
    ["ask", "/saml2_auth/login/"],
    ["ask", "/accounts/logout/"],
    ["leave", PROVIDER_URL, RETURN_TO],
  ]);
  expect(hasPendingProviderSignIn()).toBe(true);
});

it.each([
  ["a refusal", { status: 503, data: {} }],
  ["an answer without an address", { status: 200, data: { result: {} } }],
])("opens the sign-in page after %s", async (_name, answer) => {
  login = answer;
  await start("github");
  expect(app.location.pathname).toBe("/auth/jwt/login");
  expect(new URLSearchParams(app.location.search).get("returnTo")).toBe(
    RETURN_TO,
  );
  expect(events.map(([kind]) => kind)).not.toContain("leave");
  expect(hasPendingProviderSignIn()).toBe(false);
});
