import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const axios = vi.hoisted(() => ({ defaults: { headers: { common: {} } } }));
vi.mock("src/utils/axios", () => ({ default: axios }));
vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test/",
}));

import { HANDOFF_DENIED_PATH, redeemAuthHandoff } from "../handoff-redeem";
import { SAML_AUTH_GENERATION_KEY } from "../saml-bootstrap";
import {
  flows,
  handoffCode,
  resetIntake,
  runHandoffIntake,
} from "./auth-url-fixtures";

const LANDING = "/dashboard/develop";
const CODE = handoffCode("A");
const REDEEM_URL = "https://api.example.test/accounts/handoff/redeem/";

let listeners;
let fetchMock;

const granted = (body) => ({ ok: true, status: 200, json: async () => body });

// Lands on `address` and runs the shipped index.html intake, as a page load does.
function land(address) {
  window.history.replaceState(null, "", address);
  runHandoffIntake();
}

// window.location.replace starts a new document, which jsdom cannot do. A
// plain object stands in for the current address and records the request.
function stubLocation(pathname = LANDING) {
  const replace = vi.fn();
  vi.stubGlobal("location", {
    origin: "http://localhost:3000",
    pathname,
    search: "",
    hash: "",
    href: `http://localhost:3000${pathname}`,
    replace,
  });
  return replace;
}

beforeEach(() => {
  resetIntake();
  localStorage.clear();
  sessionStorage.clear();
  axios.defaults.headers.common = {
    Authorization: "Bearer old-token",
    "X-Organization-Id": "org-b",
    "X-Workspace-Id": "workspace-b",
  };
  vi.stubGlobal("crypto", { randomUUID: () => "handoff-generation" });
  fetchMock = vi.fn(async () =>
    granted({ access: "new-access", refresh: "new-refresh" }),
  );
  vi.stubGlobal("fetch", fetchMock);
  listeners = vi.spyOn(window, "addEventListener");
});

afterEach(() => {
  for (const [type, listener, options] of listeners.mock.calls) {
    window.removeEventListener(type, listener, options);
  }
  listeners.mockRestore();
  vi.unstubAllGlobals();
  resetIntake();
});

describe("index.html sign-in handoff intake", () => {
  it("takes the handoff out of the address and holds it once", () => {
    land(
      `${LANDING}?tab=all#handoff=${CODE}&kind=sso&next=%2Fdashboard%2Fruns&is_new_user=true`,
    );

    expect(window.location.pathname).toBe(LANDING);
    expect(window.location.search).toBe("?tab=all");
    expect(window.location.hash).toBe("");
    expect(window.location.href).not.toContain(CODE);
    expect(Object.keys(window)).not.toContain("__authHandoff");
    expect(window.__authHandoff).toEqual({
      code: CODE,
      kind: "sso",
      next: "/dashboard/runs",
      isNewUser: "true",
      auth: null,
    });
    expect(window.__authHandoff).toBeNull();
  });

  it.each(flows.filter(([, , carried]) => carried.startsWith("#handoff=")))(
    "leaves no sign-in value in the %s landing address",
    (_flow, landing, carried) => {
      land(`${landing}${carried}`);

      expect(window.location.href).toBe(
        new URL(landing, window.location.origin).href,
      );
      expect(window.__authHandoff.code).toMatch(/^[A-Za-z0-9_-]{43}$/);
    },
  );

  it("keeps the other fragment parameters", () => {
    land(`${LANDING}#tab=runs&handoff=${CODE}&kind=saml&auth=saml`);

    expect(window.location.hash).toBe("#tab=runs");
    expect(window.__authHandoff).toMatchObject({
      code: CODE,
      kind: "saml",
      auth: "saml",
    });
  });

  it("leaves an address without a handoff unchanged", () => {
    land("/docs?x=1#section-2");

    expect(window.location.pathname + window.location.search).toBe(
      "/docs?x=1",
    );
    expect(window.location.hash).toBe("#section-2");
    expect(window.__authHandoff).toBeUndefined();
  });

  it("holds no code when the handoff parameter repeats", () => {
    land(`${LANDING}#handoff=${CODE}&handoff=${handoffCode("B")}&kind=sso`);

    expect(window.location.hash).toBe("");
    expect(window.__authHandoff.code).toBeNull();
  });

  it("takes a handoff that arrives as a fragment navigation on an open page", async () => {
    land(LANDING);
    const announced = vi.fn();
    window.addEventListener("auth:handoff", announced);

    window.location.hash = `handoff=${CODE}&kind=sso`;

    await vi.waitFor(() => expect(announced).toHaveBeenCalledTimes(1));
    expect(window.location.href).not.toContain(CODE);
    expect(window.__authHandoff).toMatchObject({ code: CODE, kind: "sso" });
  });
});

describe("redeemAuthHandoff", () => {
  it("does nothing without a handoff", async () => {
    land(LANDING);

    await expect(redeemAuthHandoff()).resolves.toBe("none");
    expect(fetchMock).not.toHaveBeenCalled();
    expect(localStorage.getItem("accessToken")).toBeNull();
  });

  it("exchanges the code with one POST and starts the session", async () => {
    land(
      `${LANDING}#handoff=${CODE}&kind=sso&next=%2Fdashboard%2Fruns&is_new_user=true`,
    );

    await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toBe(REDEEM_URL);
    expect(options).toMatchObject({
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "include",
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "strict-origin",
    });
    expect(JSON.parse(options.body)).toEqual({ code: CODE, kind: "sso" });

    expect(localStorage.getItem("accessToken")).toBe("new-access");
    expect(localStorage.getItem("refreshToken")).toBe("new-refresh");
    expect(localStorage.getItem("isNewOAuthSignup")).toBe("1");
    expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
      "handoff-generation",
    );
    expect(axios.defaults.headers.common).toEqual({
      Authorization: "Bearer new-access",
    });
    // A safe next opens in place, before the first render.
    expect(window.location.pathname).toBe("/dashboard/runs");
    expect(localStorage.getItem("initial-render")).toBe("done");

    // The code is spent: a second call has nothing to redeem.
    await expect(redeemAuthHandoff()).resolves.toBe("none");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("starts an AWS Marketplace session the same way", async () => {
    land(`${LANDING}#handoff=${CODE}&kind=aws_marketplace&new_org=true`);

    await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

    const [, options] = fetchMock.mock.calls[0];
    expect(JSON.parse(options.body)).toEqual({
      code: CODE,
      kind: "aws_marketplace",
    });
    expect(localStorage.getItem("accessToken")).toBe("new-access");
    expect(localStorage.getItem("refreshToken")).toBe("new-refresh");
  });

  it("returns to a stored in-app path before next", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");
    land(`${LANDING}#handoff=${CODE}&kind=sso&next=%2Fdashboard%2Fruns`);

    await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

    expect(window.location.pathname + window.location.search).toBe(
      "/dashboard/observe?tab=runs",
    );
    expect(localStorage.getItem("initial-render")).toBe("done");
    expect(localStorage.getItem("redirectUrl")).toBeNull();
  });

  it.each(["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"])(
    "keeps the landing page when the stored path is not in-app (stored=%j)",
    async (stored) => {
      localStorage.setItem("redirectUrl", stored);
      land(`${LANDING}#handoff=${CODE}&kind=sso&is_new_user=false`);

      await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

      expect(localStorage.getItem("accessToken")).toBe("new-access");
      expect(localStorage.getItem("redirectUrl")).toBeNull();
      expect(localStorage.getItem("initial-render")).toBeNull();
      expect(localStorage.getItem("isNewOAuthSignup")).toBeNull();
      expect(window.location.pathname).toBe(LANDING);
    },
  );

  it("ignores an unsafe next", async () => {
    land(`${LANDING}#handoff=${CODE}&kind=sso&next=%2F%2Fevil.example`);

    await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

    expect(window.location.pathname).toBe(LANDING);
    expect(localStorage.getItem("initial-render")).toBeNull();
  });

  it("removes a stored refresh token the new session does not have", async () => {
    localStorage.setItem("refreshToken", "old-refresh");
    fetchMock.mockResolvedValueOnce(granted({ access: "new-access" }));
    land(`${LANDING}#handoff=${CODE}&kind=sso`);

    await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

    expect(localStorage.getItem("accessToken")).toBe("new-access");
    expect(localStorage.getItem("refreshToken")).toBeNull();
  });

  it("starts a SAML session and keeps next for the auth guard", async () => {
    localStorage.setItem("refreshToken", "old-refresh");
    localStorage.setItem("rememberMe", "true");
    sessionStorage.setItem("organizationId", "org-b");
    fetchMock.mockResolvedValueOnce(granted({ access: "saml-access" }));
    land(
      `${LANDING}#handoff=${CODE}&kind=saml&next=%2Fdashboard%2Fobserve&auth=saml`,
    );

    await expect(redeemAuthHandoff()).resolves.toBe("redeemed");

    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      code: CODE,
      kind: "saml",
    });
    expect(localStorage.getItem("accessToken")).toBe("saml-access");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(localStorage.getItem("rememberMe")).toBeNull();
    expect(sessionStorage.getItem("organizationId")).toBeNull();
    expect(sessionStorage.getItem("fai_saml_next")).toBe("/dashboard/observe");
    expect(sessionStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
      "handoff-generation",
    );
    expect(axios.defaults.headers.common).toEqual({
      Authorization: "Bearer saml-access",
    });
    expect(window.location.pathname).toBe(LANDING);
  });

  it.each([
    ["a code of the wrong length", `handoff=${CODE.slice(1)}&kind=sso`],
    ["a code with other characters", `handoff=${"%2B".repeat(43)}&kind=sso`],
    ["an unknown kind", `handoff=${CODE}&kind=oauth`],
    ["no kind", `handoff=${CODE}`],
    ["an empty code", "handoff=&kind=sso"],
  ])(
    "opens the login page for %s without a request",
    async (_case, fragment) => {
      land(`${LANDING}#${fragment}`);
      const replace = stubLocation();

      await expect(redeemAuthHandoff()).resolves.toBe("denied");

      expect(fetchMock).not.toHaveBeenCalled();
      expect(replace).toHaveBeenCalledWith(HANDOFF_DENIED_PATH);
      expect(HANDOFF_DENIED_PATH).toBe("/auth/jwt/login?denied=true");
      expect(localStorage.getItem("accessToken")).toBeNull();
    },
  );

  it.each([
    [
      "the server turns the code down",
      async () => ({ ok: false, status: 400 }),
    ],
    ["the request fails", async () => Promise.reject(new TypeError("offline"))],
    ["the reply has no access token", async () => granted({ refresh: "r" })],
  ])("opens the login page when %s", async (_case, reply) => {
    fetchMock.mockImplementationOnce(reply);
    land(`${LANDING}#handoff=${CODE}&kind=sso`);
    const replace = stubLocation();

    await expect(redeemAuthHandoff()).resolves.toBe("denied");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(replace).toHaveBeenCalledWith(HANDOFF_DENIED_PATH);
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(axios.defaults.headers.common.Authorization).toBe(
      "Bearer old-token",
    );
  });

  it("opens the destination as a new document for a handoff on an open page", async () => {
    land(`${LANDING}#handoff=${CODE}&kind=sso`);
    const replace = stubLocation();

    await expect(redeemAuthHandoff({ reload: true })).resolves.toBe(
      "redeemed",
    );

    expect(localStorage.getItem("accessToken")).toBe("new-access");
    expect(replace).toHaveBeenCalledWith(LANDING);
  });
});
