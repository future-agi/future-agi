import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";

import { describe, expect, it } from "vitest";

// Every policy the frontend is served with lets the same frames load: Vercel's
// header rules and the nginx header config in the frontend and standalone
// images. The Helm chart's copy of that nginx config is byte-identical to it
// (deploy/tests/test_image_standards.py).
const read = (path) => readFileSync(resolve(process.cwd(), path), "utf8");

// The product embeds these in iframes: the HubSpot meeting scheduler (Pricing),
// Arcade demos (synthetic data, knowledge base, workbench help) and Studio,
// which `omega dev` serves on the person's own computer, on a port it picks
// (sections/omega/studio/connect-link.js).
const PRODUCT_FRAME_HOSTS = [
  "https://meetings.hubspot.com",
  "https://demo.arcade.software",
  "https://app.arcade.software",
  "http://127.0.0.1:*",
  "http://localhost:*",
];

const sources = (csp, name) => {
  const directive = csp
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith(`${name} `));
  return directive ? [...new Set(directive.split(/\s+/).slice(1))].sort() : [];
};
const frameSrc = (csp) => sources(csp, "frame-src");

const vercelPolicies = () =>
  JSON.parse(read("vercel.json"))
    .headers.flatMap((rule) => rule.headers || [])
    .filter((header) => header.key === "Content-Security-Policy")
    .map((header) => header.value);

const nginxPolicy = () => {
  const match = read("security-headers.conf").match(
    /add_header Content-Security-Policy "([^"]*)"/,
  );
  expect(match).not.toBeNull();
  return match[1];
};

// The Vite dev server's list of directives (vite.config.js).
const devPolicy = () => {
  const match = read("vite.config.js").match(
    /"Content-Security-Policy": \[([^\]]*)\]\.join/,
  );
  expect(match).not.toBeNull();
  return [...match[1].matchAll(/"([^"]+)"/g)].map((line) => line[1]).join("; ");
};

describe("served CSP frame-src", () => {
  it("allows the same frames in every served policy, the product's embeds included", () => {
    const vercel = vercelPolicies();
    expect(vercel.length).toBeGreaterThan(0);
    const expected = frameSrc(vercel[0]);
    PRODUCT_FRAME_HOSTS.forEach((host) => expect(expected).toContain(host));
    vercel.forEach((csp) => expect(frameSrc(csp)).toEqual(expected));
    expect(frameSrc(nginxPolicy())).toEqual(expected);
    expect(frameSrc(devPolicy())).toEqual(expected);
  });
});

describe("served CSP connect-src", () => {
  // A knowledge base file is downloaded with the person's sign-in and previewed
  // from its blob: URL, which the preview reads with fetch (PdfPreviewDrawer).
  // `http:`, `https:` and `'self'` do not cover blob:.
  it("lets the file preview read a downloaded blob in every served policy", () => {
    const policies = [...vercelPolicies(), nginxPolicy(), devPolicy()];
    expect(policies.length).toBeGreaterThan(2);
    policies.forEach((csp) =>
      expect(sources(csp, "connect-src")).toContain("blob:"),
    );
  });

  it("keeps the Helm chart's copy of the header file identical", () => {
    expect(
      read("../deploy/helm/futureagi/files/frontend/security-headers.conf"),
    ).toBe(read("security-headers.conf"));
  });
});

describe("served CSP img-src and media-src", () => {
  // A self-hosted install starts on http://localhost:3000 with its API on
  // http://localhost:8000, which serves the Hub's Readme and publisher
  // pictures: another origin, and not https.
  it.each(["img-src", "media-src"])(
    "%s lets an install opened over http show what its own API serves",
    (name) => {
      for (const csp of [nginxPolicy(), devPolicy()])
        expect(sources(csp, name)).toEqual(
          expect.arrayContaining(["'self'", "http:", "https:"]),
        );
    },
  );
});
