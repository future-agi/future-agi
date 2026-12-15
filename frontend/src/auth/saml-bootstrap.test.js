import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const axios = vi.hoisted(() => ({
  defaults: {
    headers: {
      common: {},
    },
  },
}));

vi.mock("src/utils/axios", () => ({ default: axios }));

import {
  bootstrapSamlSession,
  isSafeSamlNext,
  SAML_AUTH_GENERATION_KEY,
} from "./saml-bootstrap";

describe("SAML bootstrap barrier", () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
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

  it("replaces a prior browser session before providers can render", () => {
    localStorage.setItem("refreshToken", "old-refresh");
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("redirectUrl", "/dashboard/observe");
    sessionStorage.setItem("organizationId", "org-b");
    sessionStorage.setItem("workspaceId", "workspace-b");

    expect(
      bootstrapSamlSession({
        accessToken: "saml-token",
        next: "/dashboard/develop/runs",
      }),
    ).toBe(true);

    expect(localStorage.getItem("accessToken")).toBe("saml-token");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(localStorage.getItem("rememberMe")).toBeNull();
    expect(localStorage.getItem("redirectUrl")).toBeNull();
    expect(sessionStorage.getItem("organizationId")).toBeNull();
    expect(sessionStorage.getItem("workspaceId")).toBeNull();
    expect(sessionStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
      "saml-generation",
    );
    expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
      "saml-generation",
    );
    expect(sessionStorage.getItem("fai_saml_next")).toBe(
      "/dashboard/develop/runs",
    );
    expect(axios.defaults.headers.common).toEqual({
      Authorization: "Bearer saml-token",
    });
  });

  it("starts no session without an access token from the handoff", () => {
    window.history.replaceState(
      null,
      "",
      "/?sso_token=address-token&auth=saml&next=%2Fdashboard",
    );

    expect(bootstrapSamlSession()).toBe(false);
    expect(bootstrapSamlSession({ accessToken: "" })).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
    expect(axios.defaults.headers.common.Authorization).toBe(
      "Bearer old-token",
    );
  });

  it("keeps no unsafe next path", () => {
    expect(
      bootstrapSamlSession({
        accessToken: "saml-token",
        next: "//evil.example",
      }),
    ).toBe(true);
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
  });

  it.each(["//evil.example", "https://evil.example", "/safe\\evil", "x"])(
    "rejects unsafe next path %s",
    (next) => {
      expect(isSafeSamlNext(next)).toBe(false);
    },
  );
});
