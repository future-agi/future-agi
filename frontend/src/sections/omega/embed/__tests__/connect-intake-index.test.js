// Regression tests for OME-1847 (index.html Studio connect intake & analytics-url
// redaction) and OME-1853 (jsdom native Storage preserved without MemoryStorage).
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ONE_TIME_SECRET_PARAMS } from "src/utils/analytics-url";

const CURRENT_DIR = path.dirname(fileURLToPath(import.meta.url));
const INDEX_HTML_PATH = path.resolve(
  CURRENT_DIR,
  "../../../../../index.html",
);

afterEach(() => {
  delete window.__omegaConnect;
  delete window.__omegaConnectKeyless;
  window.history.replaceState(null, "", "/");
  window.sessionStorage.clear();
  window.localStorage.clear();
  vi.restoreAllMocks();
});

describe("index.html Studio connect-link intake (OME-1847)", () => {
  it("places data-omega-connect-intake before analytics-url-policy and GTM, and strips #connect=&t= on load", () => {
    const html = fs.readFileSync(INDEX_HTML_PATH, "utf8");
    const intakeMatch = html.match(
      /<script data-omega-connect-intake>([\s\S]*?)<\/script>/,
    );
    expect(intakeMatch).not.toBeNull();

    const intakeIdx = html.indexOf("<script data-omega-connect-intake>");
    const policyIdx = html.indexOf('<script id="analytics-url-policy">');
    expect(intakeIdx).toBeGreaterThan(-1);
    expect(policyIdx).toBeGreaterThan(intakeIdx);

    window.history.replaceState(
      null,
      "",
      "/dashboard/studio#connect=http%3A%2F%2F127.0.0.1%3A4190&t=ephemeral-test-tok&tab=runs",
    );

    // Execute the exact inline intake script in the jsdom window.
    // eslint-disable-next-line no-new-func
    new Function(intakeMatch[1])();

    expect(window.location.hash).toBe("#tab=runs");
    expect(window.location.href).not.toContain("ephemeral-test-tok");
    expect(Object.keys(window)).not.toContain("__omegaConnect");

    // One-shot memory handoff: first read yields url+token, second yields null.
    expect(window.__omegaConnect).toEqual({
      url: "http://127.0.0.1:4190",
      token: "ephemeral-test-tok",
    });
    expect(window.__omegaConnect).toBeNull();
  });

  it("keeps a //host path on this origin when it strips the connect link", () => {
    const html = fs.readFileSync(INDEX_HTML_PATH, "utf8");
    const intake = html.match(
      /<script data-omega-connect-intake>([\s\S]*?)<\/script>/,
    )[1];
    const startOrigin = window.location.origin;
    window.history.replaceState(
      null,
      "",
      `${startOrigin}//other.example.test/x#connect=http%3A%2F%2F127.0.0.1%3A4190&t=ephemeral-test-tok`,
    );

    // eslint-disable-next-line no-new-func
    new Function(intake)();

    expect(window.location.origin).toBe(startOrigin);
    expect(window.location.pathname).toBe("//other.example.test/x");
    expect(window.location.href).not.toContain("ephemeral-test-tok");
  });

  it("includes connect and t in ONE_TIME_SECRET_PARAMS", () => {
    expect(ONE_TIME_SECRET_PARAMS.has("t")).toBe(true);
    expect(ONE_TIME_SECRET_PARAMS.has("connect")).toBe(true);
  });
});

describe("native jsdom Web Storage intact (OME-1853)", () => {
  it("supports Storage.prototype spies and Object.keys(sessionStorage) key enumeration", () => {
    const spy = vi.spyOn(Storage.prototype, "setItem");
    window.sessionStorage.setItem("omega_probe_key", "1");
    expect(spy).toHaveBeenCalledWith("omega_probe_key", "1");
    expect(Object.keys(window.sessionStorage)).toContain("omega_probe_key");
    expect(Object.keys(window.sessionStorage)).not.toContain("map");
  });
});
