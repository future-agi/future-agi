import { describe, expect, it } from "vitest";
import { resolveGoogleSiteKey } from "src/config-global";

describe("resolveGoogleSiteKey", () => {
  it("uses the runtime key when the build has none", () => {
    expect(
      resolveGoogleSiteKey(
        { VITE_GOOGLE_SITE_KEY: "runtime-site-key" },
        { VITE_GOOGLE_SITE_KEY: "" },
      ),
    ).toBe("runtime-site-key");
  });

  it("prefers the runtime key over the build key", () => {
    expect(
      resolveGoogleSiteKey(
        { VITE_GOOGLE_SITE_KEY: "runtime-site-key" },
        { VITE_GOOGLE_SITE_KEY: "build-site-key" },
      ),
    ).toBe("runtime-site-key");
  });

  it("falls back to the build key when the runtime entry is empty", () => {
    // docker-entrypoint.sh writes "" for a variable that is not set.
    expect(
      resolveGoogleSiteKey(
        { VITE_GOOGLE_SITE_KEY: "" },
        { VITE_GOOGLE_SITE_KEY: "build-site-key" },
      ),
    ).toBe("build-site-key");
  });

  it("is empty when neither sets a key, and trims whitespace", () => {
    expect(resolveGoogleSiteKey({}, {})).toBe("");
    expect(resolveGoogleSiteKey({ VITE_GOOGLE_SITE_KEY: "  key  " }, {})).toBe(
      "key",
    );
  });
});
