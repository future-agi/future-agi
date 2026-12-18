import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import zlib from "node:zlib";
import { describe, expect, it } from "vitest";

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

describe("connector top-200 brand logo coverage and suite deduplication", () => {
  it("resolves a product-specific non-initials logo in light and dark mode for every top-200 active app", () => {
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
        }
      }
    }
    expect(failures).toEqual([]);
  });

  it("covers servicenow, klaviyo, freshdesk, and distinct vendor suite marks", () => {
    const activeById = new Map(loadActiveCatalog().map((a) => [a.id, a]));
    for (const id of ["servicenow", "klaviyo", "freshdesk"]) {
      const app = activeById.get(id) || { id, name: id };
      for (const mode of ["light", "dark"]) {
        const res = resolveAppLogo(app, mode);
        expect(res.kind, `${id} (${mode})`).toBe("product");
        expect(res.src, `${id} (${mode})`).toMatch(/^\/assets\/icons\/apps\//);
      }
    }

    const suiteSamples = [
      ["azure-aks", "azure-blob-storage", "azure-cosmos-db", "microsoft-azure"],
      ["zoho-analytics", "zoho-books", "zoho-crm", "zoho-desk"],
      ["adobe-acrobat-sign", "adobe-analytics", "adobe-firefly", "adobe-lightroom"],
      ["sap-analytics-cloud", "sap-ariba", "sap-concur", "sap-s4hana"],
      ["microsoft-ads", "microsoft-defender", "microsoft-entra-id", "microsoft-sentinel"],
      ["google-admin", "google-compute-engine", "google-gke", "google-secops"],
    ];
    for (const suite of suiteSamples) {
      const hashes = new Set();
      for (const id of suite) {
        const entry = APP_LOGOS[id];
        expect(entry?.light, id).toBeTruthy();
        const filePath = path.join(PUBLIC_DIR, entry.light.replace(/^\//, ""));
        expect(fs.existsSync(filePath), filePath).toBe(true);
        hashes.add(
          crypto.createHash("sha256").update(fs.readFileSync(filePath)).digest("hex"),
        );
      }
      expect(hashes.size, `distinct SVGs for ${suite.join(",")}`).toBe(suite.length);
    }
  });

  it("has zero byte-identical SVG files across frontend/public/assets/icons/apps", () => {
    const byHash = new Map();
    const files = fs.readdirSync(ICONS_DIR).filter((f) => f.endsWith(".svg"));
    expect(files.length).toBeGreaterThan(700);
    for (const file of files) {
      const raw = fs.readFileSync(path.join(ICONS_DIR, file), "utf8");
      expect(raw, file).not.toMatch(/<script\b/i);
      const h = crypto.createHash("sha256").update(raw).digest("hex");
      if (!byHash.has(h)) byHash.set(h, []);
      byHash.get(h).push(file);
    }
    const dupGroups = [...byHash.values()].filter((g) => g.length > 1);
    expect(dupGroups).toEqual([]);
  });

  it("publishes a valid logo-coverage-report.json with 200/200 top-200 coverage", () => {
    expect(fs.existsSync(REPORT_PATH)).toBe(true);
    const report = JSON.parse(fs.readFileSync(REPORT_PATH, "utf8"));
    expect(report.schema).toBe("connector-logo-coverage-report/v1");
    expect(report.top_200.covered_product_specific).toBe(200);
    expect(report.top_200.initials).toBe(0);
    expect(report.top_200.suite_parent).toBe(0);
    expect(report.duplicate_svg_groups_count).toBe(0);
  });
});
