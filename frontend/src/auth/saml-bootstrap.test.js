import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const axios = vi.hoisted(() => ({
  post: vi.fn(),
  defaults: {
    headers: {
      common: {},
    },
  },
}));

vi.mock("src/utils/axios", () => ({
  default: axios,
  endpoints: {
    auth: {
      handoffRedeem: "/accounts/handoff/redeem/",
    },
  },
}));

import { paths } from "src/routes/paths";
import { SS_KEY_TWO_FA_CHALLENGE } from "src/utils/sessionKeys";
import { markAuthMethodPending } from "./last-auth-method";
import {
  awaitPendingSsoHandoff,
  bootstrapSamlSession,
  hasPendingSsoHandoff,
  isSafeSamlNext,
  replaceLocationWithout,
  SAML_AUTH_GENERATION_KEY,
} from "./saml-bootstrap";

describe("SSO and SAML bootstrap barrier", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    axios.post.mockReset();
    axios.defaults.headers.common = {
      Authorization: "Bearer old-token",
      "X-Organization-Id": "org-b",
      "X-Workspace-Id": "workspace-b",
    };
    vi.stubGlobal("crypto", { randomUUID: () => "saml-generation" });
    window.history.replaceState(null, "", "/dashboard/develop");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("replaces a prior browser session and redeems a SAML handoff code via POST", async () => {
    localStorage.setItem("refreshToken", "old-refresh");
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("redirectUrl", "/dashboard/stale");
    sessionStorage.setItem("organizationId", "org-b");
    sessionStorage.setItem("workspaceId", "workspace-b");
    axios.post.mockResolvedValueOnce({
      data: { access: "saml-token", refresh: null },
    });
    window.history.replaceState(
      null,
      "",
      "/?sso_code=saml-code-value&auth=saml&next=%2Fdashboard%2Fdevelop%2Fruns",
    );

    expect(bootstrapSamlSession()).toBe(true);
    // URL is scrubbed and old credentials wiped before React mounts.
    expect(window.location.search).toBe("");
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(sessionStorage.getItem("organizationId")).toBeNull();
    expect(sessionStorage.getItem("workspaceId")).toBeNull();
    expect(sessionStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
      "saml-generation",
    );
    expect(sessionStorage.getItem("fai_saml_next")).toBe(
      "/dashboard/develop/runs",
    );
    expect(axios.defaults.headers.common).toEqual({});

    await expect(awaitPendingSsoHandoff()).resolves.toBe("saml-token");
    expect(axios.post).toHaveBeenCalledWith(
      "/accounts/handoff/redeem/",
      { code: "saml-code-value", kind: "saml" },
      { withCredentials: true, headers: { Authorization: "" } },
    );
    expect(localStorage.getItem("accessToken")).toBe("saml-token");
    expect(axios.defaults.headers.common.Authorization).toBe(
      "Bearer saml-token",
    );
  });

  it("redeems an OAuth sso_code via POST without leaking it in the URL", async () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe");
    axios.post.mockResolvedValueOnce({
      data: { access: "oauth-token", refresh: null },
    });
    window.history.replaceState(
      null,
      "",
      "/dashboard/develop?sso_code=oauth-code-value&is_new_user=true",
    );

    expect(bootstrapSamlSession()).toBe(true);
    expect(window.location.search).toBe("");
    expect(sessionStorage.getItem("fai_oauth_handoff")).toBe("1");
    expect(localStorage.getItem("isNewOAuthSignup")).toBe("1");
    expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/observe");

    await expect(awaitPendingSsoHandoff()).resolves.toBe("oauth-token");
    expect(axios.post).toHaveBeenCalledWith(
      "/accounts/handoff/redeem/",
      { code: "oauth-code-value", kind: "sso" },
      { withCredentials: true, headers: { Authorization: "" } },
    );
    expect(localStorage.getItem("accessToken")).toBe("oauth-token");
  });

  it("redeems a SAML handoff code from URL fragment parameters", async () => {
    localStorage.setItem("refreshToken", "old-refresh");
    sessionStorage.setItem("organizationId", "org-b");
    axios.post.mockResolvedValueOnce({
      data: { access: "saml-fragment-token", refresh: null },
    });
    window.history.replaceState(
      null,
      "",
      "/#sso_code=saml-fragment-code&auth=saml&next=%2Fdashboard%2Fdevelop%2Fruns",
    );

    expect(bootstrapSamlSession()).toBe(true);

    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(sessionStorage.getItem("organizationId")).toBeNull();
    expect(sessionStorage.getItem("fai_saml_next")).toBe(
      "/dashboard/develop/runs",
    );
    expect(window.location.search).toBe("");
    expect(window.location.hash).toBe("");

    await expect(awaitPendingSsoHandoff()).resolves.toBe("saml-fragment-token");
    expect(axios.post).toHaveBeenCalledWith(
      "/accounts/handoff/redeem/",
      { code: "saml-fragment-code", kind: "saml" },
      { withCredentials: true, headers: { Authorization: "" } },
    );
    expect(localStorage.getItem("accessToken")).toBe("saml-fragment-token");
  });

  it("prefers fragment parameters over query parameters and clears both", async () => {
    axios.post.mockResolvedValueOnce({
      data: { access: "hash-token", refresh: null },
    });
    window.history.replaceState(
      null,
      "",
      "/?sso_code=query-code&auth=saml&next=%2Fdashboard%2Fold&tab=runs#sso_code=hash-code&auth=saml&next=%2Fdashboard%2Fnew",
    );

    expect(bootstrapSamlSession()).toBe(true);

    expect(sessionStorage.getItem("fai_saml_next")).toBe("/dashboard/new");
    expect(window.location.search).toBe("?tab=runs");
    expect(window.location.hash).toBe("");
    await expect(awaitPendingSsoHandoff()).resolves.toBe("hash-token");
    expect(axios.post).toHaveBeenCalledWith(
      "/accounts/handoff/redeem/",
      { code: "hash-code", kind: "saml" },
      { withCredentials: true, headers: { Authorization: "" } },
    );
  });

  it("ignores legacy sso_token query params", async () => {
    window.history.replaceState(null, "", "/?sso_token=legacy-token&auth=saml");

    expect(bootstrapSamlSession()).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
    await expect(awaitPendingSsoHandoff()).resolves.toBeNull();
  });

  it("ignores a legacy sso_token in the URL fragment", () => {
    window.history.replaceState(null, "", "/#sso_token=oauth-token&auth=saml");

    expect(bootstrapSamlSession()).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  });

  // A page loaded before one-time codes started the sign-in, or an API from
  // before them answered it.
  describe("a query sso_token in a browser that just started a sign-in", () => {
    it("finishes a social sign-in and removes the token from the address", async () => {
      markAuthMethodPending("google");
      localStorage.setItem("refreshToken", "old-refresh");
      localStorage.setItem("redirectUrl", "/dashboard/observe");
      sessionStorage.setItem("organizationId", "org-b");
      window.history.replaceState(
        null,
        "",
        "/dashboard/develop?sso_token=legacy-token&is_new_user=true&tab=runs",
      );

      expect(bootstrapSamlSession()).toBe(true);

      expect(window.location.search).toBe("?tab=runs");
      expect(localStorage.getItem("accessToken")).toBe("legacy-token");
      expect(axios.defaults.headers.common).toEqual({
        Authorization: "Bearer legacy-token",
      });
      expect(localStorage.getItem("refreshToken")).toBeNull();
      expect(sessionStorage.getItem("organizationId")).toBeNull();
      expect(sessionStorage.getItem("fai_oauth_handoff")).toBe("1");
      expect(localStorage.getItem("isNewOAuthSignup")).toBe("1");
      expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/observe");
      expect(axios.post).not.toHaveBeenCalled();
      expect(hasPendingSsoHandoff()).toBe(false);

      // Once: the address holds nothing for a second run to read.
      localStorage.removeItem("accessToken");
      expect(bootstrapSamlSession()).toBe(false);
      expect(localStorage.getItem("accessToken")).toBeNull();
    });

    it("finishes a SAML sign-in and keeps only a safe next", () => {
      markAuthMethodPending("sso");
      window.history.replaceState(
        null,
        "",
        "/dashboard/develop?sso_token=legacy-token&next=%2Fdashboard%2Fdevelop%2Fruns&auth=saml",
      );

      expect(bootstrapSamlSession()).toBe(true);

      expect(window.location.search).toBe("");
      expect(localStorage.getItem("accessToken")).toBe("legacy-token");
      expect(sessionStorage.getItem("fai_saml_next")).toBe(
        "/dashboard/develop/runs",
      );
      expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
        "saml-generation",
      );

      window.history.replaceState(
        null,
        "",
        "/dashboard/develop?sso_token=legacy-token&next=%2F%2Fevil.example&auth=saml",
      );
      expect(bootstrapSamlSession()).toBe(true);
      expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
    });

    it("redeems the one-time code when both are present", async () => {
      markAuthMethodPending("google");
      axios.post.mockResolvedValueOnce({ data: { access: "code-token" } });
      window.history.replaceState(
        null,
        "",
        "/dashboard/develop?sso_token=legacy-token#sso_code=one-time-code",
      );

      expect(bootstrapSamlSession()).toBe(true);
      expect(window.location.href).not.toContain("legacy-token");
      await expect(awaitPendingSsoHandoff()).resolves.toBe("code-token");
      expect(localStorage.getItem("accessToken")).toBe("code-token");
    });

    it.each(["email", "passkey"])(
      "ignores it when the sign-in that was started is by %s",
      (method) => {
        markAuthMethodPending(method);
        window.history.replaceState(null, "", "/?sso_token=legacy-token");

        expect(bootstrapSamlSession()).toBe(false);
        expect(localStorage.getItem("accessToken")).toBeNull();
      },
    );

    it("ignores one in the fragment, where no release put it", () => {
      markAuthMethodPending("google");
      window.history.replaceState(null, "", "/#sso_token=legacy-token");

      expect(bootstrapSamlSession()).toBe(false);
      expect(localStorage.getItem("accessToken")).toBeNull();
    });
  });

  describe("replaceLocationWithout", () => {
    it("leaves the location alone when none of the names is present", () => {
      window.history.replaceState({ keep: 1 }, "", "/page?a=x%20y#tab");
      replaceLocationWithout(["sso_code"]);
      expect(window.location.search).toBe("?a=x%20y");
      expect(window.location.hash).toBe("#tab");
      expect(window.history.state).toEqual({ keep: 1 });
    });

    it("strips the fragment names and keeps an untouched query as written", () => {
      window.history.replaceState(null, "", "/page?a=x%20y#sso_code=c&b=2");
      replaceLocationWithout(["sso_code"]);
      expect(window.location.search).toBe("?a=x%20y");
      expect(window.location.hash).toBe("#b=2");
    });

    it("strips the query names and keeps a plain fragment", () => {
      window.history.replaceState(null, "", "/page?sso_code=c&a=1#section");
      replaceLocationWithout(["sso_code"], "/other");
      expect(window.location.pathname).toBe("/other");
      expect(window.location.search).toBe("?a=1");
      expect(window.location.hash).toBe("#section");
    });
  });

  describe("two-factor challenge arrival", () => {
    const TOKEN = "3fa85f64-5717-4562-b3fc-2c963f66afa6";
    const stored = () =>
      JSON.parse(sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE));

    it("stores a fragment challenge and replaces the URL with the two-factor page", () => {
      localStorage.setItem("accessToken", "old-access");
      localStorage.setItem("rememberMe", "true");
      sessionStorage.setItem("organizationId", "org-b");
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=totp%2Cpasskey%2Crecovery&next=%2Fdashboard%2Fobserve&auth=google`,
      );

      expect(bootstrapSamlSession()).toBe(false);

      expect(stored()).toEqual({
        challengeToken: TOKEN,
        methods: ["totp", "passkey", "recovery"],
      });
      expect(window.location.pathname).toBe(paths.auth.jwt.twoFactor);
      expect(window.location.search).toBe("");
      expect(window.location.hash).toBe("");
      expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/observe");
      expect(localStorage.getItem("accessToken")).toBeNull();
      expect(localStorage.getItem("rememberMe")).toBeNull();
      expect(sessionStorage.getItem("organizationId")).toBeNull();
      expect(axios.defaults.headers.common).toEqual({});
      expect(axios.post).not.toHaveBeenCalled();
      expect(hasPendingSsoHandoff()).toBe(false);
    });

    it("reads a query challenge from an older backend and keeps other params", () => {
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop?requires_two_factor=true&challenge_token=${TOKEN}&methods=totp&auth=github&tab=runs`,
      );

      expect(bootstrapSamlSession()).toBe(false);

      expect(stored()).toEqual({ challengeToken: TOKEN, methods: ["totp"] });
      expect(window.location.pathname).toBe(paths.auth.jwt.twoFactor);
      expect(window.location.search).toBe("?tab=runs");
      expect(window.location.href).not.toContain(TOKEN);
    });

    it("keeps an earlier OAuth return path over next", () => {
      localStorage.setItem("redirectUrl", "/dashboard/earlier");
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=totp&next=%2Fdashboard%2Fobserve&auth=microsoft`,
      );

      bootstrapSamlSession();

      expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/earlier");
    });

    it("replaces a stale return path with the SAML next", () => {
      localStorage.setItem("redirectUrl", "/dashboard/stale");
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=totp&next=%2Fdashboard%2Fobserve&auth=saml`,
      );

      bootstrapSamlSession();

      expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/observe");
    });

    it("drops an unsafe next", () => {
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=totp&next=%2F%2Fevil.example&auth=saml`,
      );

      bootstrapSamlSession();

      expect(localStorage.getItem("redirectUrl")).toBeNull();
      expect(stored().challengeToken).toBe(TOKEN);
    });

    it("bumps the SAML sign-in generation for a SAML arrival", () => {
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=totp&auth=saml`,
      );

      bootstrapSamlSession();

      expect(sessionStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
        "saml-generation",
      );
      expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
        "saml-generation",
      );
    });

    it("leaves the SAML sign-in generation alone for a social arrival", () => {
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop#requires_two_factor=true&challenge_token=${TOKEN}&methods=totp&auth=google`,
      );

      bootstrapSamlSession();

      expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBeNull();
    });

    it.each([
      ["an empty", ""],
      ["a short", "short"],
      ["a non-UUID", "challenge-token-value"],
    ])(
      "only strips the params in place for %s challenge token",
      (_label, token) => {
        const earlier = JSON.stringify({
          challengeToken: TOKEN,
          methods: ["totp"],
        });
        sessionStorage.setItem(SS_KEY_TWO_FA_CHALLENGE, earlier);
        localStorage.setItem("accessToken", "kept-access");
        localStorage.setItem("redirectUrl", "/dashboard/earlier");
        sessionStorage.setItem("organizationId", "org-b");
        window.history.replaceState(
          null,
          "",
          `/dashboard/develop?tab=runs#requires_two_factor=true&challenge_token=${token}&methods=totp&next=%2Fdashboard%2Fobserve&auth=saml&keep=1`,
        );

        expect(bootstrapSamlSession()).toBe(false);

        expect(window.location.pathname).toBe("/dashboard/develop");
        expect(window.location.search).toBe("?tab=runs");
        expect(window.location.hash).toBe("#keep=1");
        expect(sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE)).toBe(earlier);
        expect(localStorage.getItem("accessToken")).toBe("kept-access");
        expect(localStorage.getItem("redirectUrl")).toBe("/dashboard/earlier");
        expect(sessionStorage.getItem("organizationId")).toBe("org-b");
        expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBeNull();
        expect(axios.defaults.headers.common.Authorization).toBe(
          "Bearer old-token",
        );
      },
    );

    it("does nothing without requires_two_factor", () => {
      localStorage.setItem("accessToken", "kept-access");
      window.history.replaceState(
        null,
        "",
        `/dashboard/develop?challenge_token=${TOKEN}&methods=totp`,
      );

      expect(bootstrapSamlSession()).toBe(false);

      expect(sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE)).toBeNull();
      expect(localStorage.getItem("accessToken")).toBe("kept-access");
      expect(window.location.pathname).toBe("/dashboard/develop");
    });
  });

  it.each(["//evil.example", "https://evil.example", "/safe\\evil", "x"])(
    "rejects unsafe next path %s",
    (next) => {
      expect(isSafeSamlNext(next)).toBe(false);
    },
  );
});
