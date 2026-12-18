import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import zlib from "node:zlib";
import { describe, expect, it } from "vitest";

import {
  auditSvgContent,
  buildCoverageReport,
  loadSourcesManifest,
} from "../../../../../scripts/generate-connector-logo-coverage.mjs";
import { APP_LOGOS } from "../app-logos.generated";
import { resolveAppLogo } from "../app-logo-resolver";

const REPO_ROOT = path.resolve(process.cwd(), "..");
const CATALOG_PATH = path.join(
  REPO_ROOT,
  "futureagi/agentcc/connector_catalog/catalog.json.gz",
);
const PUBLIC_DIR = path.join(REPO_ROOT, "frontend/public");
const ICONS_DIR = path.join(PUBLIC_DIR, "assets/icons/apps");
const REPORT_PATH = path.join(
  REPO_ROOT,
  "agentcc-gateway/catalog/connectors/logo-coverage-report.json",
);
const DIST_REPORT_PATH = path.join(
  REPO_ROOT,
  "agentcc-gateway/catalog/connectors/dist/logo-coverage-report.json",
);

function loadActiveCatalog() {
  const raw = JSON.parse(
    zlib.gunzipSync(fs.readFileSync(CATALOG_PATH)).toString("utf8"),
  );
  return (raw.apps || [])
    .filter((a) => (a.lifecycle && a.lifecycle.status) !== "sunset")
    .sort((a, b) =>
      String(a.name || a.id).localeCompare(String(b.name || b.id), undefined, {
        sensitivity: "base",
      }),
    );
}

describe("connector top-200 real vendor brand logo coverage and anti-placeholder gates", () => {
  it("resolves a valid, non-placeholder, product-specific logo in light and dark mode for every top-200 active app", () => {
    const active = loadActiveCatalog();
    expect(active.length).toBeGreaterThanOrEqual(200);
    const top200 = active.slice(0, 200);

    const failures = [];
    for (const app of top200) {
      for (const mode of ["light", "dark"]) {
        const resolved = resolveAppLogo(app, mode);
        if (
          !resolved.src ||
          resolved.kind === "initials" ||
          resolved.kind === "suite_parent"
        ) {
          failures.push(`${app.id} (${mode}): kind=${resolved.kind}`);
          continue;
        }
        if (resolved.src.startsWith("/assets/")) {
          const fullPath = path.join(
            PUBLIC_DIR,
            resolved.src.replace(/^\//, ""),
          );
          if (!fs.existsSync(fullPath)) {
            failures.push(`${app.id} (${mode}): missing file ${resolved.src}`);
            continue;
          }
          const issues = auditSvgContent(fs.readFileSync(fullPath, "utf8"));
          if (issues.length > 0) {
            failures.push(
              `${app.id} (${mode}): ${resolved.src} -> ${issues.join(",")}`,
            );
          }
        }
      }
    }
    expect(failures).toEqual([]);
  });

  it("verifies real, distinct vendor marks for servicenow, klaviyo, freshdesk, clay, cvent, ashby, constructor-io, and vendor suites", () => {
    const activeById = new Map(loadActiveCatalog().map((a) => [a.id, a]));
    const priorityIds = [
      "servicenow",
      "klaviyo",
      "freshdesk",
      "clay",
      "cvent",
      "ashby",
      "constructor-io",
    ];
    const priorityHashes = new Set();

    for (const id of priorityIds) {
      const app = activeById.get(id) || { id, name: id };
      for (const mode of ["light", "dark"]) {
        const res = resolveAppLogo(app, mode);
        expect(res.kind, `${id} (${mode})`).toBe("product");
        expect(res.src, `${id} (${mode})`).toMatch(/^\/assets\/icons\/apps\//);
        const filePath = path.join(PUBLIC_DIR, res.src.replace(/^\//, ""));
        expect(fs.existsSync(filePath), filePath).toBe(true);
        const raw = fs.readFileSync(filePath, "utf8");
        expect(auditSvgContent(raw), `${id} (${mode})`).toEqual([]);
        if (mode === "light") {
          priorityHashes.add(
            crypto.createHash("sha256").update(raw).digest("hex"),
          );
        }
      }
    }
    expect(priorityHashes.size).toBe(priorityIds.length);

    const suiteSamples = [
      [
        "azure-aks",
        "azure-blob-storage",
        "azure-cache-redis",
        "azure-cloud-mcp",
        "azure-container-apps",
        "azure-cosmos-db",
        "azure-front-door",
        "azure-sql-db",
        "microsoft-azure",
      ],
      [
        "zoho-analytics",
        "zoho-bookings",
        "zoho-books",
        "zoho-crm",
        "zoho-desk",
        "zoho-mail",
        "zoho-people",
        "zoho-sign",
      ],
      [
        "adobe-acrobat-sign",
        "adobe-analytics",
        "adobe-cc",
        "adobe-commerce",
        "adobe-firefly",
        "adobe-lightroom",
        "adobe-stock",
        "adobe-workfront",
      ],
      [
        "sap-analytics-cloud",
        "sap-ariba",
        "sap-business-one",
        "sap-concur",
        "sap-s4hana",
        "sap-successfactors",
      ],
      [
        "microsoft-ads",
        "microsoft-defender",
        "microsoft-entra-id",
        "microsoft-planner",
        "microsoft-sentinel",
        "microsoft-todo",
      ],
      [
        "google-admin",
        "google-compute-engine",
        "google-contacts",
        "google-gke",
        "google-secops",
      ],
      [
        "cloudflare-browser-mcp",
        "cloudflare-containers-mcp",
        "cloudflare-dem-mcp",
        "cloudflare-dns-mcp",
        "cloudflare-docs-mcp",
        "cloudflare-graphql-mcp",
        "cloudflare-logpush-mcp",
        "cloudflare-obs-mcp",
        "cloudflare-radar-mcp",
        "cloudflare-builds-mcp",
      ],
    ];
    for (const suite of suiteSamples) {
      const hashes = new Set();
      for (const id of suite) {
        const entry = APP_LOGOS[id];
        expect(entry?.light, id).toBeTruthy();
        const filePath = path.join(PUBLIC_DIR, entry.light.replace(/^\//, ""));
        expect(fs.existsSync(filePath), filePath).toBe(true);
        const raw = fs.readFileSync(filePath, "utf8");
        expect(auditSvgContent(raw), id).toEqual([]);
        hashes.add(crypto.createHash("sha256").update(raw).digest("hex"));
      }
      expect(hashes.size, `distinct SVGs for ${suite.join(",")}`).toBe(
        suite.length,
      );
    }
  });

  it("hard-fails on any broken/undefined SVG, generated data-brand/corner-dot template, or byte-identical duplicate across apps icons", () => {
    const byHash = new Map();
    const violations = [];
    const files = fs
      .readdirSync(ICONS_DIR)
      .filter((f) => f.endsWith(".svg"))
      .sort();
    expect(files.length).toBeGreaterThan(700);

    for (const file of files) {
      const raw = fs.readFileSync(path.join(ICONS_DIR, file), "utf8");
      const issues = auditSvgContent(raw);
      if (issues.length > 0) {
        violations.push(`${file}: ${issues.join(",")}`);
      }
      const h = crypto.createHash("sha256").update(raw).digest("hex");
      if (!byHash.has(h)) byHash.set(h, []);
      byHash.get(h).push(file);
    }
    expect(violations).toEqual([]);
    const dupGroups = [...byHash.values()].filter((g) => g.length > 1);
    expect(dupGroups).toEqual([]);
  });

  it("enforces complete source and license manifest entries for all top-200 apps and rejects placeholder templates in auditSvgContent", () => {
    const active = loadActiveCatalog();
    const top200 = active.slice(0, 200);
    const manifest = loadSourcesManifest();
    expect(manifest.schema).toBe("connector-logo-sources-manifest/v1");

    const missing = [];
    for (const app of top200) {
      const id = String(app.id || "").toLowerCase();
      const entry = manifest.entries?.[id];
      if (!entry?.source || !entry?.license) {
        missing.push(id);
      }
    }
    expect(missing).toEqual([]);

    // Prove the anti-placeholder and broken-SVG detector itself hard-fails on bad inputs
    expect(
      auditSvgContent(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">undefined</svg>',
      ),
    ).toContain("contains_undefined");
    expect(
      auditSvgContent(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32" data-brand="fake"><rect width="32" height="32" rx="7"/><circle cx="25" cy="7" r="1.4" opacity="0.85"/></svg>',
      ),
    ).toEqual(
      expect.arrayContaining([
        "generated_data_brand_template",
        "generated_corner_dot_placeholder",
      ]),
    );
  });

  it("publishes synchronized v2 logo-coverage-report.json in catalog root and dist/ with 200/200 verified real marks", () => {
    const expected = buildCoverageReport();
    for (const reportFile of [REPORT_PATH, DIST_REPORT_PATH]) {
      expect(fs.existsSync(reportFile), reportFile).toBe(true);
      const report = JSON.parse(fs.readFileSync(reportFile, "utf8"));
      expect(report).toEqual(expected);
      expect(report.schema).toBe("connector-logo-coverage-report/v2");
      expect(report.top_200.covered_product_specific).toBe(200);
      expect(report.top_200.initials).toBe(0);
      expect(report.top_200.suite_parent).toBe(0);
      expect(report.top_200.rejected_placeholder_or_broken).toBe(0);
      expect(report.broken_svg_count).toBe(0);
      expect(report.placeholder_svg_count).toBe(0);
      expect(report.duplicate_svg_groups_count).toBe(0);
      expect(report.top_200_missing_manifest_count).toBe(0);
      expect(report.top_200_provenance.length).toBe(200);
    }
  });
});
