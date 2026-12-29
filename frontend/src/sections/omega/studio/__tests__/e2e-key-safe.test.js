// OME-1847: a failed Studio e2e step names the step without printing the test
// server's key (assertion messages, navigation errors, leak reports).
import fs from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const require = createRequire(import.meta.url);
const E2E_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../e2e",
);
const {
  gotoWithKey,
  holdsKey,
  linkKey,
  withoutKey,
} = require("../e2e/key-safe.cjs");

const KEY = "studioTestKey_0123456789abcdef";
const LINK = `http://localhost:3051/dashboard/studio#connect=http://127.0.0.1:4190&t=${KEY}`;

describe("Studio e2e key-safe steps (OME-1847)", () => {
  it("a failed navigation to a key-bearing link is rethrown without the key", async () => {
    const page = {
      goto: async (url) => {
        throw new Error(
          `page.goto: net::ERR_CONNECTION_REFUSED at ${url}\nCall log:\n  - navigating to "${url}", waiting until "load"`,
        );
      },
    };
    const failure = await gotoWithKey(page, LINK).catch((error) => error);
    expect(failure).toBeInstanceOf(Error);
    expect(failure.message).toContain("ERR_CONNECTION_REFUSED");
    expect(failure.message.includes(KEY)).toBe(false);
    expect(String(failure.stack).includes(KEY)).toBe(false);
  });

  it("a short key is removed too, plain or URL-encoded", async () => {
    const shortKey = "a+b/c=";
    const link = `http://localhost:3051/dashboard/studio#connect=x&t=${encodeURIComponent(shortKey)}`;
    const page = {
      goto: async () => {
        throw new Error(`timeout: ${shortKey} ${encodeURIComponent(shortKey)}`);
      },
    };
    const failure = await gotoWithKey(page, link).catch((error) => error);
    expect(failure.message.includes(shortKey)).toBe(false);
    expect(failure.message.includes(encodeURIComponent(shortKey))).toBe(false);
  });

  it("a successful navigation returns the page's response", async () => {
    const response = { ok: () => true };
    const page = { goto: async () => response };
    await expect(gotoWithKey(page, LINK)).resolves.toBe(response);
  });

  it("holdsKey answers with a boolean, never the key", () => {
    expect(holdsKey(`stored ${KEY}`, KEY)).toBe(true);
    expect(holdsKey("nothing here", KEY)).toBe(false);
    expect(holdsKey(undefined, KEY)).toBe(false);
    expect(() => holdsKey("text", "")).toThrow(TypeError);
  });

  it("the Studio specs check and open keys only through the key-safe steps", () => {
    for (const spec of ["studio.e2e.cjs", "screens.e2e.cjs"]) {
      const source = fs.readFileSync(path.join(E2E_DIR, spec), "utf8");
      // An expected key in not.toContain() is printed when the check fails.
      expect(source, spec).not.toMatch(/\.not\.toContain\(\s*\w+\.token\b/);
      // A failed page.goto() prints the link, and these links carry the key.
      expect(source, spec).not.toMatch(/page\.goto\(\s*\w+\.futureAgiLink/);
      expect(source, spec).not.toMatch(
        /page\.goto\(\s*`[^`]*&t=\$\{\w+\.token\}/,
      );
    }
  });

  it("leak reports and link parsing keep the key out", () => {
    expect(linkKey(LINK)).toBe(KEY);
    expect(linkKey("not a url")).toBeNull();
    expect(
      withoutKey(
        `https://sink.example/collect?u=${encodeURIComponent(LINK)}`,
        KEY,
      ),
    ).not.toContain(KEY);
  });
});
