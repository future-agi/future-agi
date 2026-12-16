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

import {
  awaitPendingSsoHandoff,
  bootstrapSamlSession,
  isSafeSamlNext,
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

  it("ignores legacy sso_token query params", async () => {
    window.history.replaceState(null, "", "/?sso_token=legacy-token&auth=saml");

    expect(bootstrapSamlSession()).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
    await expect(awaitPendingSsoHandoff()).resolves.toBeNull();
  });

  it.each(["//evil.example", "https://evil.example", "/safe\\evil", "x"])(
    "rejects unsafe next path %s",
    (next) => {
      expect(isSafeSamlNext(next)).toBe(false);
    },
  );
});
