import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// Cloud serves the UI from Vercel with frontend/vercel.json; Standalone and
// Helm serve it with nginx and frontend/security-headers.conf. Every HTML
// response carries the same Content-Security-Policy header, with one
// difference: nginx also lets images and media load over http:, because a
// self-hosted install's stored files are often on an http:// address. Cloud's
// files are on https://, so vercel.json leaves http: out there.
// Vitest runs in frontend/.
const read = (name) => readFileSync(name, "utf8");

const CSP = "Content-Security-Policy";

const nginxPolicy = () => {
  const match = read("security-headers.conf").match(
    new RegExp(`^add_header ${CSP} "([^"]+)" always;$`, "m"),
  );
  expect(match, `${CSP} in security-headers.conf`).not.toBeNull();
  return match[1];
};

const directive = (policy, name) =>
  policy
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith(`${name} `));

const withoutHttpFiles = (policy) =>
  ["img-src", "media-src"].reduce((result, name) => {
    const allowed = directive(result, name);
    return result.replace(allowed, allowed.replace(" http: ", " "));
  }, policy);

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
    "%s sends the nginx CSP policy without http: images and media",
    (_source, rule) => {
      const values = rule.headers
        .filter((header) => header.key === CSP)
        .map((header) => header.value);
      expect(values).toEqual([withoutHttpFiles(nginxPolicy())]);
    },
  );

  it.each(["img-src", "media-src"])(
    "nginx's %s shows a self-hosted install's files on http:// addresses",
    (name) => {
      expect(directive(nginxPolicy(), name)).toBe(
        `${name} 'self' data: blob: http: https:`,
      );
    },
  );

  // The knowledge base preview holds the file as a blob: address and reads it;
  // the player of a voice call (wavesurfer-multitrack) reads a short silence
  // from a data: address before it draws the recording.
  it("lets the page read a file it holds itself", () => {
    expect(directive(nginxPolicy(), "connect-src")).toBe(
      "connect-src 'self' data: blob: http: https: ws: wss:",
    );
    // The development server sends the same directive.
    expect(read("vite.config.js")).toContain(
      `"${directive(nginxPolicy(), "connect-src")}"`,
    );
  });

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
