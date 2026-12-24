// Regression tests for OME-1847: sign-out clears held API keys and deployment
// access tokens, in-flight key creation after sign-out is discarded, and
// Studio e2e diagnostics redact ephemeral test-server tokens.
import { createRequire } from "node:module";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPanelKey, forgetKey, heldKey, holdKey } from "../keyStore";
import {
  forgetAllAccessTokens,
  heldAccessToken,
  keepAccessToken,
} from "../../deployments/lib/accessTokens";
import { resetAllUserStores } from "src/utils/auth/clearStores";

const require = createRequire(import.meta.url);
const { sanitizeDiagnostics } = require("../../studio/e2e/omega-dev.cjs");

afterEach(() => {
  forgetKey();
  forgetAllAccessTokens();
  localStorage.removeItem("accessToken");
});

beforeEach(() => localStorage.setItem("accessToken", "session-1"));

describe("sign-out secret clearing and Studio e2e redaction (OME-1847)", () => {
  it("resetAllUserStores clears held API key pairs and deployment access tokens even with no panel mounted", () => {
    holdKey({
      keyId: "k-1",
      name: "Test key",
      apiKey: "test-api-key-alpha",
      secretKey: "test-secret-key-beta",
      organizationId: "org-1",
      userId: "user-1",
    });
    keepAccessToken(
      { id: "dep-1", name: "agent-a", accessToken: "test-deploy-tok-1" },
      { userId: "user-1", organizationId: "org-1" },
    );

    expect(heldKey()).not.toBeNull();
    expect(
      heldAccessToken("dep-1", { userId: "user-1", organizationId: "org-1" }),
    ).toBe("test-deploy-tok-1");
    // Bound to user-1 / org-1: another user cannot read it.
    expect(
      heldAccessToken("dep-1", { userId: "user-2", organizationId: "org-1" }),
    ).toBeNull();

    resetAllUserStores();

    expect(heldKey()).toBeNull();
    expect(
      heldAccessToken("dep-1", { userId: "user-1", organizationId: "org-1" }),
    ).toBeNull();
  });

  it("discards an in-flight createPanelKey response if sign-out runs before it resolves", async () => {
    let resolvePost;
    const post = vi.fn(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const pending = createPanelKey({
      organizationId: "org-1",
      userId: "user-1",
      post,
    });

    // Sign out while key minting is still in flight.
    resetAllUserStores();

    resolvePost({
      data: {
        result: {
          key_id: "k-late",
          key_name: "Late key",
          api_key: "test-late-api-key",
          secret_key: "test-late-secret-key",
        },
      },
    });

    const created = await pending;
    expect(created).toBeNull();
    expect(heldKey()).toBeNull();
  });

  it("sanitizeDiagnostics redacts Studio test-server keys from startup failure logs", () => {
    const syntheticKey = "testKeyValue_0123456789abcdef_0123456789abc";
    const raw = [
      `Open http://127.0.0.1:4190/#t=${syntheticKey}`,
      `Open in Future AGI: http://localhost:3051/dashboard/studio#connect=http://127.0.0.1:4190&t=${syntheticKey}`,
      `Authorization: Bearer ${syntheticKey}`,
    ].join("\n");

    const cleaned = sanitizeDiagnostics(raw);
    expect(cleaned).not.toContain(syntheticKey);
    expect(cleaned).toContain("[REDACTED]");
  });
});
