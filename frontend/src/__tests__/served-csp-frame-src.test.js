import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";

import { describe, expect, it } from "vitest";

// Every policy the frontend is served with lets the same frames load: Vercel's
// header rules and the nginx header config in the frontend and standalone
// images. The Helm chart's copy of that nginx config is byte-identical to it
// (deploy/tests/test_image_standards.py).
const read = (path) => readFileSync(resolve(process.cwd(), path), "utf8");

// The product embeds these in iframes: the HubSpot meeting scheduler (Pricing)
// and Arcade demos (synthetic data, knowledge base, workbench help).
const PRODUCT_FRAME_HOSTS = [
  "https://meetings.hubspot.com",
  "https://demo.arcade.software",
  "https://app.arcade.software",
];

const frameSrc = (csp) => {
  const directive = csp
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith("frame-src "));
  return directive ? [...new Set(directive.split(/\s+/).slice(1))].sort() : [];
};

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

describe("served CSP frame-src", () => {
  it("allows the same frames in every served policy, the product's embeds included", () => {
    const vercel = vercelPolicies();
    expect(vercel.length).toBeGreaterThan(0);
    const expected = frameSrc(vercel[0]);
    PRODUCT_FRAME_HOSTS.forEach((host) => expect(expected).toContain(host));
    vercel.forEach((csp) => expect(frameSrc(csp)).toEqual(expected));
    expect(frameSrc(nginxPolicy())).toEqual(expected);
  });
});
