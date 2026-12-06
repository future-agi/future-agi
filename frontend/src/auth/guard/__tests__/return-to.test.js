import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { loginHrefWithReturnTo } from "../return-to";
import { scrubSamlBreadcrumb } from "src/utils/saml-telemetry-urls";
import { isReplayHeldUrl } from "src/utils/replay-route-guard";

// Synthetic signed URL and search words, typed into the Skills search field.
const signed =
  "https://files.example.test/report.pdf?sv=2024&sig=c0ffee5b&se=2026";
const typed = `quarterly ${signed}`;
// The address the Skills page writes (setSearchParams: each value encoded
// once).
const skills = {
  pathname: "/dashboard/skills",
  search: `?${new URLSearchParams({ search: typed, tag: "x" })}`,
};
const base = "https://app.example.test";

describe("the sign-in link AuthGuard builds (returnTo)", () => {
  it("is built by AuthGuard from the page address", () => {
    const source = readFileSync("src/auth/guard/auth-guard.jsx", "utf8");
    expect(source).toContain(
      "loginHrefWithReturnTo(loginPaths[method], window.location)",
    );
  });

  it("encodes returnTo once, and the search survives the round trip", () => {
    const login = loginHrefWithReturnTo("/auth/jwt/login", skills);
    expect(login).toBe(
      `/auth/jwt/login?returnTo=${encodeURIComponent(`${skills.pathname}${skills.search}`)}`,
    );
    // GuestGuard and the login view read returnTo with URLSearchParams (one
    // decoding step): the address comes back as it was.
    const returnTo = new URL(login, base).searchParams.get("returnTo");
    expect(returnTo).toBe(`${skills.pathname}${skills.search}`);
    // The page they return to reads the search as typed, signed URL and all.
    const back = new URL(returnTo, base).searchParams;
    expect(back.get("search")).toBe(typed);
    expect(back.get("tag")).toBe("x");
  });

  it("telemetry keeps the link without the search, and Replay is held on it", () => {
    const login = loginHrefWithReturnTo("/auth/jwt/login", skills);
    const { data } = scrubSamlBreadcrumb({
      category: "navigation",
      data: { from: `${skills.pathname}${skills.search}`, to: login },
    });
    expect(data).toEqual({
      from: "/dashboard/skills?tag=x",
      to: `/auth/jwt/login?returnTo=${encodeURIComponent("/dashboard/skills?tag=x")}`,
    });
    expect(JSON.stringify(data)).not.toMatch(/quarterly|c0ffee5b/);
    // Replay's Meta event would write the address as it is.
    expect(isReplayHeldUrl(login)).toBe(true);
    expect(isReplayHeldUrl(`${skills.pathname}${skills.search}`)).toBe(true);
    expect(
      isReplayHeldUrl(loginHrefWithReturnTo("/auth/jwt/login", {
        pathname: "/dashboard/skills",
        search: "?tag=x",
      })),
    ).toBe(false);
  });
});
