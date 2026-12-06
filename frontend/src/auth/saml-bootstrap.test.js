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
import {
  batchSubmissionScope,
  forgetBatchSubmissionsInMemory,
  loadBatchSubmission,
  saveBatchSubmission,
} from "src/sections/gateway/settings/hooks/batchSubmissionStore";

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
    sessionStorage.setItem("organizationId", "org-b");
    sessionStorage.setItem("workspaceId", "workspace-b");
    window.history.replaceState(
      null,
      "",
      "/?sso_token=saml-token&auth=saml&next=%2Fdashboard%2Fdevelop%2Fruns",
    );

    expect(bootstrapSamlSession()).toBe(true);

    expect(localStorage.getItem("accessToken")).toBe("saml-token");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(sessionStorage.getItem("organizationId")).toBeNull();
    expect(sessionStorage.getItem("workspaceId")).toBeNull();
    expect(sessionStorage.getItem(SAML_AUTH_GENERATION_KEY)).toBe(
      "saml-generation",
    );
    expect(sessionStorage.getItem("fai_saml_next")).toBe(
      "/dashboard/develop/runs",
    );
    expect(axios.defaults.headers.common).toEqual({
      Authorization: "Bearer saml-token",
    });
    expect(window.location.search).toBe("");
  });

  it("removes the previous session's pending batch submissions", () => {
    forgetBatchSubmissionsInMemory();
    const scope = batchSubmissionScope("org-b", "user-b", "default");
    saveBatchSubmission(scope, {
      key: "user-b-key",
      createdAt: Date.now(),
      hadUnknownOutcome: true,
      requests: [{ model: "m", messages: [{ role: "user", content: "b" }] }],
      maxConcurrency: 5,
    });
    sessionStorage.setItem("unrelated", "kept");
    expect(
      sessionStorage.getItem(
        "agentcc-batch-submission:v2:org-b:user-b:default",
      ),
    ).not.toBeNull();
    window.history.replaceState(null, "", "/?sso_token=saml-token&auth=saml");

    expect(bootstrapSamlSession()).toBe(true);

    expect(
      sessionStorage.getItem(
        "agentcc-batch-submission:v2:org-b:user-b:default",
      ),
    ).toBeNull();
    // With it gone from sessionStorage, a load falls back to the in-memory
    // copy, which is gone too.
    expect(loadBatchSubmission(scope)).toBeNull();
    expect(sessionStorage.getItem("unrelated")).toBe("kept");
  });

  it("does not treat OAuth redirects as a SAML bootstrap", () => {
    window.history.replaceState(null, "", "/?sso_token=oauth-token");

    expect(bootstrapSamlSession()).toBe(false);
    expect(localStorage.getItem("accessToken")).toBeNull();
  });

  it.each(["//evil.example", "https://evil.example", "/safe\\evil", "x"])(
    "rejects unsafe next path %s",
    (next) => {
      expect(isSafeSamlNext(next)).toBe(false);
    },
  );
});
