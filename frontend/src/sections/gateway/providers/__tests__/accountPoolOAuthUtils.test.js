import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import {
  extractPoolError,
  hasSavedOAuthClient,
  isBrowserOAuthCallbackSupported,
  isLoopbackHostname,
  normalizeOAuthProviderId,
  parseOAuthCallbackInput,
} from "../accountPoolOAuthUtils";
import { oauthProviderMetaFor, providerBrandFor } from "../providerBrands";

describe("accountPoolOAuthUtils", () => {
  it("recognizes loopback hostnames", () => {
    expect(isLoopbackHostname("localhost")).toBe(true);
    expect(isLoopbackHostname("app.localhost")).toBe(true);
    expect(isLoopbackHostname("127.0.0.1")).toBe(true);
    expect(isLoopbackHostname("127.0.0.2")).toBe(true);
    expect(isLoopbackHostname("[::1]")).toBe(true);
    expect(isLoopbackHostname("192.168.1.50")).toBe(false);
    expect(isLoopbackHostname("app.example.com")).toBe(false);
  });

  it("enforces RFC 8252 §7.3 browser OAuth callback rules", () => {
    expect(
      isBrowserOAuthCallbackSupported(
        "https://app.example.com/dashboard/gateway/accounts",
      ),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported(
        "http://localhost:3031/dashboard/gateway/accounts",
      ),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported(
        "http://127.0.0.1:3031/dashboard/gateway/accounts",
      ),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported(
        "http://[::1]:3031/dashboard/gateway/accounts",
      ),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported(
        "http://192.168.1.50:3000/dashboard/gateway/accounts",
      ),
    ).toBe(false);
    expect(
      isBrowserOAuthCallbackSupported(
        "http://app.example.com/dashboard/gateway/accounts",
      ),
    ).toBe(false);
    expect(
      isBrowserOAuthCallbackSupported(
        "https://10.0.0.5/dashboard/gateway/accounts",
      ),
    ).toBe(false);
    expect(
      isBrowserOAuthCallbackSupported(
        "http://127.0.0.2:3031/dashboard/gateway/accounts",
      ),
    ).toBe(true);
    expect(
      isBrowserOAuthCallbackSupported(
        "https://100.64.0.1/dashboard/gateway/accounts",
      ),
    ).toBe(false);
    expect(
      isBrowserOAuthCallbackSupported(
        "https://[fd00::1]/dashboard/gateway/accounts",
      ),
    ).toBe(false);
    expect(
      isBrowserOAuthCallbackSupported(
        "https://[fe80::1]/dashboard/gateway/accounts",
      ),
    ).toBe(false);
    expect(
      isBrowserOAuthCallbackSupported("ftp://app.example.com/callback"),
    ).toBe(false);
  });

  it("normalizes OAuth provider aliases and matches saved client configs", () => {
    expect(normalizeOAuthProviderId("anthropic")).toBe("anthropic-oauth");
    expect(normalizeOAuthProviderId("anthropic-oauth")).toBe("anthropic-oauth");
    expect(normalizeOAuthProviderId("claude")).toBe("anthropic-oauth");
    expect(normalizeOAuthProviderId("claude-oauth")).toBe("anthropic-oauth");
    expect(normalizeOAuthProviderId("claude-pro")).toBe("anthropic-oauth");
    expect(normalizeOAuthProviderId("claude-max")).toBe("anthropic-oauth");
    expect(normalizeOAuthProviderId("codex")).toBe("openai-codex");
    expect(normalizeOAuthProviderId("gemini")).toBe("google-oauth");
    expect(normalizeOAuthProviderId("github")).toBe("github-models");
    expect(normalizeOAuthProviderId("grok")).toBe("xai-oauth");
    expect(normalizeOAuthProviderId("moonshot")).toBe("kimi-oauth");
    expect(normalizeOAuthProviderId("openrouter")).toBe("openrouter-oauth");
    expect(normalizeOAuthProviderId("qwen")).toBe("qwen-oauth");
    expect(normalizeOAuthProviderId("qwen-oauth")).toBe("qwen-oauth");
    expect(normalizeOAuthProviderId("dashscope")).toBe("qwen-oauth");
    expect(normalizeOAuthProviderId("alibaba")).toBe("qwen-oauth");
    expect(normalizeOAuthProviderId("azure")).toBe("azure-entra");
    expect(normalizeOAuthProviderId("azure-entra")).toBe("azure-entra");
    expect(normalizeOAuthProviderId("custom")).toBe("custom-oidc");
    expect(normalizeOAuthProviderId("custom-oidc")).toBe("custom-oidc");

    const configs = [
      { provider: "google", client_id: "g-cid-1", configured: true },
      { provider: "github-models", client_id: "", configured: false },
    ];
    expect(hasSavedOAuthClient(configs, "google-oauth")).toBe(true);
    expect(hasSavedOAuthClient(configs, "github-models")).toBe(false);
    expect(hasSavedOAuthClient([], "google-oauth")).toBe(false);
  });

  it("has no Devin or Meta sign-in", () => {
    const removed = ["devin-oauth", "meta-oauth"];
    ["devin", "cognition", "meta", "llama"].forEach((alias) => {
      expect(normalizeOAuthProviderId(alias)).toBe(alias);
    });
    const source = readFileSync(
      resolve(import.meta.dirname, "../accountPoolOAuthUtils.js"),
      "utf8",
    );
    removed.forEach((id) => {
      expect(source).not.toContain(id);
      expect(oauthProviderMetaFor(id)).toBeNull();
    });
    expect(providerBrandFor("devin")).toBeNull();
    expect(providerBrandFor("cognition")).toBeNull();
  });

  it("parses pasted callback URLs and bare authorization codes", () => {
    expect(
      parseOAuthCallbackInput(
        "http://localhost:1455/auth/callback?code=cdx_42&state=st-1",
      ),
    ).toEqual({ code: "cdx_42", state: "st-1", error: "" });
    expect(
      parseOAuthCallbackInput(
        "http://localhost:1455/auth/callback?error=access_denied",
        "st-2",
      ),
    ).toEqual({ code: "", state: "st-2", error: "access_denied" });
    expect(parseOAuthCallbackInput("bare-code-99", "st-3")).toEqual({
      code: "bare-code-99",
      state: "st-3",
      error: "",
    });
    expect(parseOAuthCallbackInput("abc123#state456", "fallback")).toEqual({
      code: "abc123",
      state: "state456",
      error: "",
    });
    expect(parseOAuthCallbackInput("abc123#", "fallback")).toEqual({
      code: "abc123",
      state: "fallback",
      error: "",
    });
  });

  it("translates raw gateway errors while keeping caller fallback when message is empty", () => {
    expect(extractPoolError({}, "Custom provider next step")).toBe(
      "Custom provider next step",
    );
    expect(
      extractPoolError({
        error: { message: "invalid input: unsupported scope requested" },
      }),
    ).toBe("Unsupported scope requested");
    expect(
      extractPoolError({
        error: {
          code: "invalid_request",
          message:
            "invalid input: redirect_uri must use https and a public host",
        },
      }),
    ).toContain("requires a public HTTPS HOST_API");
    expect(
      extractPoolError(
        {
          error: {
            code: "oauth_client_not_configured",
            message: "oauth client_id is not configured",
          },
        },
        "fallback",
        "Google Gemini",
      ),
    ).toContain("Google Gemini needs an OAuth client app");
  });
});
