/* eslint-disable react-refresh/only-export-components */
// Future AGI's backend for tests of the Omega pages, played below the real
// axios instance: the session exchange, the token refresh and the step-up.
// The Omega gateway itself is played by each test through the real client
// (realGateway).
import { AxiosError } from "axios";
import { vi } from "vitest";

import {
  DEFAULT_OMEGA_API_BASE,
  createOmegaClient,
} from "src/sections/omega/shared/omegaClient";
import { createAssertionMinter } from "src/sections/omega/shared/sessionAssertion";
import axiosInstance from "src/utils/axios";

export const EXCHANGE = "/accounts/omega/session-exchange/";
export const REFRESH = "/accounts/token/refresh/";
export const PASSWORD = "/accounts/step-up/password/";
export const STATUS = "/accounts/step-up/status/";
export const TOKEN = "omega_delegate_h.p.s";

/** What the person's Future AGI session is, for the backend. */
export const SESSION = Object.freeze({
  /** Any session that still works, however it began and however long ago. */
  LIVE: "live",
  /** The access token expired; the refresh token can get a new one. */
  EXPIRED: "expired",
  /** Revoked or signed out elsewhere: nothing renews it. */
  ENDED: "ended",
  /** Support started it for the person. */
  SUPPORT: "support",
  /** A live session that an API older than this app refuses. */
  OLD_API: "old-api",
  /** Live, started by the organization's single sign-on. */
  SAML: "saml",
});

/** Every sentence of the wall that used to ask a signed-in person to sign in. */
export const WALL =
  /sign in again|recent sign-in|recent check|still signed in|confirm it's you|sign-in can't open/i;

const refusal = (status, code, message) => ({
  status,
  data: { status: false, code, detail: message, message, error: message },
});

/** Starts it. `stop()` puts the network back. */
export function startServer() {
  const calls = [];
  const adapter = axiosInstance.defaults.adapter;
  const server = {
    session: SESSION.LIVE,
    callsTo: (path) => calls.filter((call) => call.path === path),
    stop: () => {
      axiosInstance.defaults.adapter = adapter;
      delete axiosInstance.defaults.headers.common.Authorization;
      localStorage.clear();
      sessionStorage.clear();
    },
  };
  const answer = (path) => {
    if (path === EXCHANGE) {
      if (server.session === SESSION.LIVE || server.session === SESSION.SAML)
        return {
          status: 200,
          data: { accessToken: TOKEN, tokenType: "Bearer", expiresIn: 45 },
        };
      if (server.session === SESSION.SUPPORT)
        return refusal(
          403,
          "support_session",
          "A session started by support cannot use Omega.",
        );
      if (server.session === SESSION.OLD_API)
        return refusal(
          401,
          "omega_reauthentication_required",
          "Sign in again to use Omega.",
        );
      return refusal(
        401,
        "authentication_failed",
        "Invalid browser access token",
      );
    }
    if (path === REFRESH) {
      if (server.session !== SESSION.EXPIRED)
        return refusal(400, "invalid", "Invalid token.");
      server.session = SESSION.LIVE;
      return { status: 200, data: { access: "renewed-access" } };
    }
    if (server.session === SESSION.SAML && path.includes("/step-up/"))
      return refusal(
        403,
        "saml_scoped_session",
        "Sign in with your password or OAuth to manage authentication factors or connected apps",
      );
    if (path === STATUS)
      return {
        status: 200,
        data: {
          sign_in_provider: null,
          stepped_up: false,
          stepped_up_until: null,
          window_seconds: 600,
          methods: { password: true, passkey: false, sso: false },
        },
      };
    if (path === PASSWORD)
      return {
        status: 200,
        data: { stepped_up_until: "2030-01-01T00:00:00+00:00" },
      };
    return { status: 404, data: {} };
  };
  axiosInstance.defaults.adapter = async (config) => {
    const path = new URL(config.url, "http://api.invalid").pathname;
    calls.push({
      path,
      body: config.data ? JSON.parse(config.data) : null,
      authorization: config.headers?.Authorization ?? null,
    });
    const response = { headers: {}, statusText: "", config, ...answer(path) };
    if (response.status < 400) return response;
    throw new AxiosError("refused", "ERR", config, {}, response);
  };
  return server;
}

/** This browser can renew the session ("Remember me"). */
export function rememberSession() {
  localStorage.setItem("rememberMe", "true");
  localStorage.setItem("refreshToken", "a-refresh-token");
  localStorage.setItem("accessToken", "an-old-access-token");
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
      requests.push({ route, method: init?.method ?? "GET" });
      const [status, body] = await answer(route, init);
      return new Response(JSON.stringify(body), {
        status,
        headers: { "content-type": "application/json" },
      });
    }),
  });
  return { ...client, requests };
}

/** The app's own sign-out, as the pages call it. */
export const logout = vi.fn(async () => {});
