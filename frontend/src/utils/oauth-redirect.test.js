import { describe, expect, it } from "vitest";

import {
  safeOAuthAuthorizationUrl,
  safeOAuthRedirectUrl,
} from "./oauth-redirect";

// Built by concatenation: the lint config's no-script-url rule refuses the
// scheme as a string literal, even in tests.
const SCRIPT = "java" + "script:";

describe("safeOAuthRedirectUrl", () => {
  it.each([
    "https://client.example.com/callback?code=abc&state=xyz",
    "HTTPS://Client.Example.com/callback",
    "http://localhost:3000/callback?code=abc",
    "http://127.0.0.1:33418/callback",
    "http://[::1]:8080/callback",
    "cursor://anysphere.cursor-retrieval/oauth/callback?code=abc",
    "vscode://vscode.github-authentication/did-authenticate?code=abc",
    "vscode-insiders://callback?code=abc",
    "claude://oauth/callback?code=abc",
    "windsurf://callback?code=abc",
  ])("allows %s", (value) => {
    const url = safeOAuthRedirectUrl(value);
    expect(url).not.toBeNull();
    expect(url.href).toBe(new URL(value).href);
  });

  it.each([
    `${SCRIPT}alert(document.domain)`,
    `${SCRIPT.toUpperCase()}alert(1)`,
    ` ${SCRIPT}alert(1)`,
    "java\nscript:alert(1)",
    "data:text/html,<p>synthetic</p>",
    "vbscript:msgbox(1)",
    "file:///etc/hosts",
    "blob:https://client.example.com/0000",
    "about:blank",
    "http://client.example.com/callback",
    "http://localhost.example.com/callback",
    "https://user@client.example.com/callback",
    "unknown-app://callback",
    "/relative/callback",
    "",
    null,
    undefined,
  ])("refuses %s", (value) => {
    expect(safeOAuthRedirectUrl(value)).toBeNull();
  });
});

describe("safeOAuthAuthorizationUrl", () => {
  it("allows an https authorization page", () => {
    const value = "https://auth.example.com/authorize?client_id=c1&state=s1";
    expect(safeOAuthAuthorizationUrl(value)?.href).toBe(value);
  });

  it.each([
    `${SCRIPT}alert(1)`,
    "data:text/html,<p>synthetic</p>",
    "http://auth.example.com/authorize",
    "http://localhost:9000/authorize",
    "https://user:pass@auth.example.com/authorize",
    "cursor://authorize",
    "not a url",
    undefined,
  ])("refuses %s", (value) => {
    expect(safeOAuthAuthorizationUrl(value)).toBeNull();
  });
});
