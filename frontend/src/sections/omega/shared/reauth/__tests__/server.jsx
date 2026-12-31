/* eslint-disable react-refresh/only-export-components */
// Future AGI's backend for tests of the tabs, played below the real axios
// instance: the session exchange, the step-up and its status. `fresh` says
// whether the exchange accepts the session. The Omega gateway itself is played
// by each test through the real client (realGateway).
import React, { useState } from "react";
import PropTypes from "prop-types";
import { act, fireEvent, screen } from "@testing-library/react";
import { AxiosError } from "axios";
import { vi } from "vitest";

import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  DEFAULT_OMEGA_API_BASE,
  createOmegaClient,
} from "src/sections/omega/shared/omegaClient";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";
import axiosInstance from "src/utils/axios";

export const EXCHANGE = "/accounts/omega/session-exchange/";
export const PASSWORD = "/accounts/step-up/password/";
export const STATUS = "/accounts/step-up/status/";
export const PROVIDER_LOGIN = "/saml2_auth/login/";

export const refusal = (status, code, message = "Refused") => ({
  status,
  data: { status: false, code, detail: message, message, error: message },
});
export const TOO_OLD = refusal(
  401,
  "omega_reauthentication_required",
  "Sign in again to use Omega.",
);
export const methods = (value, provider = null) => ({
  status: 200,
  data: {
    sign_in_provider: provider,
    stepped_up: false,
    stepped_up_until: null,
    window_seconds: 600,
    methods: { password: false, passkey: false, sso: true, ...value },
  },
});
export const MINTED = {
  status: 200,
  data: {
    accessToken: "omega_delegate_h.p.s",
    tokenType: "Bearer",
    expiresIn: 45,
  },
};

export const STEPPED_UP = {
  status: 200,
  data: { stepped_up_until: "2030-01-01T00:00:00+00:00" },
};

/** Starts it. `stop()` puts the network back. */
export function startServer() {
  const calls = [];
  const adapter = axiosInstance.defaults.adapter;
  const server = {
    fresh: true,
    status: methods({ password: true }),
    exchange: () => (server.fresh ? MINTED : TOO_OLD),
    stepUp: () => {
      server.fresh = true;
      return STEPPED_UP;
    },
    callsTo: (path) => calls.filter((call) => call.path === path),
    stop: () => {
      axiosInstance.defaults.adapter = adapter;
    },
  };
  axiosInstance.defaults.adapter = async (config) => {
    const path = new URL(config.url, "http://api.invalid").pathname;
    calls.push({ path, body: config.data ? JSON.parse(config.data) : null });
    let answer = { status: 404, data: {} };
    if (path === EXCHANGE) answer = await server.exchange();
    if (path === STATUS) answer = await server.status;
    if (path === PASSWORD) answer = await server.stepUp();
    if (path === PROVIDER_LOGIN)
      answer = (await server.providerLogin) ?? answer;
    const response = { headers: {}, statusText: "", config, ...answer };
    if (response.status < 400) return response;
    throw new AxiosError("refused", "ERR", config, {}, response);
  };
  return server;
}

/**
 * The real Omega client over a played gateway, with the real key minter.
 * `answer(route, init)` returns `[status, body]`. `requests` are the ones that
 * reached the gateway: a request without a key never does.
 */
export function realGateway(answer) {
  const requests = [];
  const client = createOmegaClient({
    basePath: DEFAULT_OMEGA_API_BASE,
    mintAssertion: createAssertionMinter(),
    fetchImpl: vi.fn(async (url, init) => {
      const route = String(url).slice(DEFAULT_OMEGA_API_BASE.length);
      requests.push({
        route,
        method: init?.method ?? "GET",
        key: new Headers(init?.headers).get("idempotency-key"),
        body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
      });
      const [status, body] = await answer(route, init);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
      });
    }),
  });
  const writes = () => requests.filter(({ method }) => method !== "GET");
  return { ...client, requests, writes };
}

/** A person who is signed in; `logout` is a spy. */
export const logout = vi.fn(async () => {});
export function SignedIn({ children }) {
  const [value] = useState({
    user: { id: "u1" },
    role: "Owner",
    authenticated: true,
    logout,
  });
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
SignedIn.propTypes = { children: PropTypes.node };

export const typePassword = async (value = "right") => {
  fireEvent.change(await screen.findByLabelText("Password"), {
    target: { value },
  });
  await act(async () =>
    fireEvent.click(screen.getByRole("button", { name: "Confirm" })),
  );
};

/** An answer that is held back until it is released. */
export function heldBack() {
  let release;
  const promise = new Promise((resolve) => {
    release = (value) =>
      act(async () => {
        resolve(value);
        await new Promise((done) => setTimeout(done, 0));
      });
  });
  return { promise, release };
}
