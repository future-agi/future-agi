import { describe, expect, it } from "vitest";
import { getSsoRedirectUrl, redirectHostForLog } from "../sso-redirect";

describe("SSO login response handling", () => {
  it("returns the IdP URL from the API response", () => {
    expect(
      getSsoRedirectUrl({ result: { url: "https://idp.example/sso" } }),
    ).toBe("https://idp.example/sso");
  });

  it("does not invent a redirect when the API did not return one", () => {
    expect(getSsoRedirectUrl({ message: "SSO unavailable" })).toBeNull();
  });
});

describe("Sign-in redirect logging", () => {
  it("keeps only the host, never the state or nonce", () => {
    const host = redirectHostForLog(
      "https://login.example.test/authorize?state=synthetic-state&nonce=synthetic-nonce",
    );
    expect(host).toBe("login.example.test");
  });

  it("returns null without a URL and a marker for an unparseable one", () => {
    expect(redirectHostForLog(undefined)).toBeNull();
    expect(redirectHostForLog("not a url?state=synthetic-state")).toBe(
      "unparseable",
    );
  });
});
