import { describe, expect, it } from "vitest";
import { computeLogoCoverage, resolveAppLogo } from "../app-logo-resolver";

const TOP_POPULAR_APPS = [
  "servicenow",
  "klaviyo",
  "freshdesk",
  "axiom",
  "bigquery",
  "mongodb",
  "azure",
  "gcp",
  "slack",
  "github",
  "gitlab",
  "gmail",
  "google-calendar",
  "google-drive",
  "google-docs",
  "google-sheets",
  "jira",
  "confluence",
  "linear",
  "notion",
  "hubspot",
  "salesforce",
  "stripe",
  "shopify",
  "twilio",
  "zendesk",
  "intercom",
  "datadog",
  "pagerduty",
  "sentry",
  "grafana",
  "clickhouse",
  "digitalocean",
  "incident-io",
  "okta",
  "auth0",
  "asana",
  "trello",
  "airtable",
  "figma",
  "dropbox",
  "box",
  "discord",
  "microsoft-teams",
  "microsoft-outlook",
  "zoom",
  "mailchimp",
  "sendgrid",
  "posthog",
  "mixpanel",
  "amplitude",
  "snowflake",
  "supabase",
  "vercel",
  "netlify",
  "cloudflare",
  "aws",
  "anthropic",
  "openai",
  "perplexity",
];

describe("AppLogo brand resolution and coverage", () => {
  it("resolves a non-initials brand logo for every top popular connector in light and dark mode", () => {
    for (const mode of ["light", "dark"]) {
      const report = computeLogoCoverage(
        TOP_POPULAR_APPS.map((id) => ({ id, name: id })),
        mode,
      );
      expect(report.missing_ids).toEqual([]);
      expect(report.initials).toBe(0);
      expect(report.initials_share).toBe(0);
      expect(report.total).toBe(TOP_POPULAR_APPS.length);
    }
  });

  it("prefers a per-product catalog inline SVG icon over a shared parent suite mark", () => {
    const productSvg =
      "<svg xmlns=\"http://www.w3.org/2000/svg\" viewBox=\"0 0 24 24\"><path d=\"M4 4h16v16H4z\" fill=\"#0078D4\"/></svg>";
    const resolved = resolveAppLogo(
      {
        id: "azure-unlisted-custom-service",
        name: "Azure Unlisted Custom Service",
        icon: { light: productSvg, dark: productSvg },
      },
      "light",
    );
    expect(resolved.source).toBe("catalog_icon");
    expect(resolved.src).toContain("data:image/svg+xml");
  });

  it("falls back to suite mark only when no per-product icon is present, and tracks initials separately", () => {
    const suiteResolved = resolveAppLogo(
      { id: "azure-unlisted-service", name: "Azure Unlisted Service" },
      "light",
    );
    expect(suiteResolved.source).toBe("suite");
    expect(suiteResolved.key).toBe("azure");

    const report = computeLogoCoverage(
      [
        { id: "servicenow", name: "ServiceNow" },
        { id: "azure-unlisted-service", name: "Azure Unlisted Service" },
        { id: "unknown-longtail-vendor-xyz", name: "Unknown Vendor" },
      ],
      "light",
    );
    expect(report.product).toBe(1);
    expect(report.suite).toBe(1);
    expect(report.initials).toBe(1);
    expect(report.missing_ids).toEqual(["unknown-longtail-vendor-xyz"]);
  });
});
