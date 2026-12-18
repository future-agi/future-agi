import { describe, it, expect } from "vitest";
import { hostProblem } from "../connect-request";

describe("connect-request self_hosted hostProblem", () => {
  const selfHostedPart = {
    name: "X-Harbor-URL",
    source: "customer",
    kind: "host_selector",
    hosts: ["goharbor.io"],
    hostMatch: "self_hosted",
    placeholder: "https://harbor.your-company.com",
  };

  it("accepts customer-owned self-hosted HTTPS FQDNs", () => {
    expect(
      hostProblem(selfHostedPart, "https://harbor.acme-corp.com", true),
    ).toBeNull();
    expect(
      hostProblem(selfHostedPart, "https://harbor.acme-qa.test", true),
    ).toBeNull();
  });

  it("refuses public demo, sandbox, placeholder, IP, HTTP, and single-label hosts", () => {
    for (const bad of [
      "https://demo.goharbor.io",
      "https://registry.goharbor.io",
      "https://sandbox.moodledemo.net",
      "https://harbor.your-company.com",
      "https://169.254.169.254",
      "http://harbor.acme-corp.com",
      "https://harbor",
      "https://harbor.acme-corp.com/api",
      "https://ci.jenkins.io",
      "https://meta.discourse.org",
      "https://dev.coder.com",
      "https://codeberg.org",
      "https://try.access.worldpay.com",
      "https://ci.woodpecker-ci.org",
      "https://gerrit-review.googlesource.com",
    ]) {
      expect(
        hostProblem(selfHostedPart, bad, true),
        `expected ${bad} to be rejected`,
      ).not.toBeNull();
    }
  });
});
