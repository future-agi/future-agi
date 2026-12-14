import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// Cloud serves the UI from Vercel with frontend/vercel.json; Standalone and
// Helm serve it with nginx and frontend/security-headers.conf. Every HTML
// response carries the same Content-Security-Policy-Report-Only (OME-1712).
// Vitest runs in frontend/.
const read = (name) => readFileSync(name, "utf8");

const CSP = "Content-Security-Policy-Report-Only";

const nginxPolicy = () => {
  const match = read("security-headers.conf").match(
    new RegExp(`^add_header ${CSP} "([^"]+)" always;$`, "m"),
  );
  expect(match, `${CSP} in security-headers.conf`).not.toBeNull();
  return match[1];
};

const isAssetRule = (source) =>
  source.startsWith("/assets/") || /\\\.\(js\|css/.test(source);

describe("vercel.json security headers", () => {
  const rules = JSON.parse(read("vercel.json")).headers;
  const htmlRules = rules.filter((rule) => !isAssetRule(rule.source));

  it("covers the root, the .html files and every app route", () => {
    expect(htmlRules.map((rule) => rule.source).sort()).toEqual(
      ["/", "/(.*\\.(html|htm))", "/:path((?!.*\\.).*)"].sort(),
    );
  });

  it.each(htmlRules.map((rule) => [rule.source, rule]))(
    "%s sends the nginx report-only policy",
    (_source, rule) => {
      const values = rule.headers
        .filter((header) => header.key === CSP)
        .map((header) => header.value);
      expect(values).toEqual([nginxPolicy()]);
    },
  );

  it("keeps the policy's core directives", () => {
    const policy = nginxPolicy();
    for (const directive of [
      "default-src 'self'",
      "script-src 'self'",
      "object-src 'none'",
      "base-uri 'self'",
      "frame-ancestors 'none'",
    ]) {
      expect(policy).toContain(directive);
    }
  });
});
