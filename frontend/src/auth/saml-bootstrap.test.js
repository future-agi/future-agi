import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import mainSource from "../main.jsx?raw";
import {
  onboardingStorageKey,
  resetIntake,
  runIntake,
  visit,
} from "./__tests__/auth-url-fixtures";

const axios = vi.hoisted(() => ({
  defaults: {
    headers: {
      common: {},
    },
  },
}));

vi.mock("src/utils/axios", () => ({ default: axios }));

import * as samlBootstrap from "./saml-bootstrap";

const { isSafeSamlNext, SAML_AUTH_GENERATION_KEY } = samlBootstrap;

// Run every function this module exports, the way a start-up hook would.
function runModuleAtStartup() {
  Object.values(samlBootstrap)
    .filter((value) => typeof value === "function")
    .forEach((fn) => fn());
}

const LINK =
  "/dashboard/develop?auth=saml&sso_token=fake-link-session&next=%2Fdashboard%2Fruns&keep=1#stay";

describe("SAML session in the sign-in URL", () => {
  beforeEach(() => {
    resetIntake();
    // Explicit jsdom storage, as the page's first script uses window storage.
    vi.stubGlobal("localStorage", window.localStorage);
    vi.stubGlobal("sessionStorage", window.sessionStorage);
    localStorage.clear();
    sessionStorage.clear();
    axios.defaults.headers.common = {
      Authorization: "Bearer fake-current-access",
      "X-Organization-Id": "fake-org",
      "X-Workspace-Id": "fake-workspace",
    };
    vi.stubGlobal("crypto", { randomUUID: () => "fake-generation" });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    resetIntake();
    window.localStorage.clear();
  });

  it("is not read before the first render", () => {
    expect(mainSource).not.toContain("saml-bootstrap");
    expect(mainSource).not.toContain("sso_token");
    expect(Object.keys(samlBootstrap)).not.toContain("bootstrapSamlSession");
  });

  it("does not replace a signed-in session and leaves the address bar", () => {
    localStorage.setItem("accessToken", "fake-current-access");
    localStorage.setItem("refreshToken", "fake-current-refresh");
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("redirectUrl", "/fake-return");
    sessionStorage.setItem("organizationId", "fake-org");
    sessionStorage.setItem("workspaceId", "fake-workspace");
    visit(LINK);

    runIntake();
    runModuleAtStartup();

    expect(window.location.pathname).toBe("/dashboard/develop");
    expect(window.location.search).toBe("?keep=1");
    expect(window.location.hash).toBe("#stay");
    expect(localStorage.getItem("accessToken")).toBe("fake-current-access");
    expect(localStorage.getItem("refreshToken")).toBe("fake-current-refresh");
    expect(localStorage.getItem("rememberMe")).toBe("true");
    expect(localStorage.getItem("redirectUrl")).toBe("/fake-return");
    expect(sessionStorage.getItem("organizationId")).toBe("fake-org");
    expect(sessionStorage.getItem("workspaceId")).toBe("fake-workspace");
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
    expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBeNull();
    expect(sessionStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBeNull();
    expect(axios.defaults.headers.common).toEqual({
      Authorization: "Bearer fake-current-access",
      "X-Organization-Id": "fake-org",
      "X-Workspace-Id": "fake-workspace",
    });
  });

  it("does not sign in a signed-out browser", () => {
    axios.defaults.headers.common = {};
    visit(LINK);

    runIntake();
    runModuleAtStartup();

    expect(window.location.search).toBe("?keep=1");
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(sessionStorage.getItem("fai_saml_next")).toBeNull();
    expect(localStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBeNull();
    expect(axios.defaults.headers.common).toEqual({});
  });

  it("does not discard an abandoned registration", () => {
    visit("/auth/jwt/register?onboarding_token=fake-onboarding");
    runIntake();
    const persisted = sessionStorage.getItem(onboardingStorageKey);
    expect(persisted).not.toBeNull();
    visit(LINK);

    runModuleAtStartup();

    expect(sessionStorage.getItem(onboardingStorageKey)).toBe(persisted);
    expect(localStorage.getItem("accessToken")).toBeNull();
  });

  it.each(["//evil.example", "https://evil.example", "/safe\\evil", "x"])(
    "rejects unsafe next path %s",
    (next) => {
      expect(isSafeSamlNext(next)).toBe(false);
    },
  );

  it("accepts a same-origin next path", () => {
    expect(isSafeSamlNext("/dashboard/develop/runs")).toBe(true);
  });
});
