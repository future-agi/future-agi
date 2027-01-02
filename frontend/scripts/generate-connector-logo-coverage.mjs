#!/usr/bin/env node
/* eslint-disable no-console */
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import zlib from "node:zlib";
import { fileURLToPath } from "node:url";

import { APP_LOGOS } from "../src/sections/gateway/connectors/app-logos.generated.js";
import { resolveAppLogo } from "../src/sections/gateway/connectors/app-logo-resolver.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..", "..");
const CATALOG_PATH = path.join(
  REPO_ROOT,
  "futureagi/agentcc/connector_catalog/catalog.json.gz",
);
const PUBLIC_DIR = path.join(REPO_ROOT, "frontend/public");
const ICONS_DIR = path.join(PUBLIC_DIR, "assets/icons/apps");
const MANIFEST_PATH = path.join(
  REPO_ROOT,
  "agentcc-gateway/catalog/connectors/logo-sources-manifest.json",
);
const REPORT_PATH = path.join(
  REPO_ROOT,
  "agentcc-gateway/catalog/connectors/logo-coverage-report.json",
);

// Audit an SVG payload for broken/empty content, unsafe markup, embedded raster
// wrappers, or generated placeholder templates (data-brand, corner-dot squares,
// letter-in-shape monogram templates).
export function auditSvgContent(raw) {
  const issues = [];
  if (typeof raw !== "string" || raw.trim().length === 0) {
    return ["empty_svg"];
  }
  const trimmed = raw.trim();
  if (!/^<svg\b/i.test(trimmed) || !/<\/svg>$/i.test(trimmed)) {
    issues.push("invalid_svg_envelope");
  }
  if (
    />\s*(?:undefined|null|NaN)\s*</i.test(trimmed) ||
    /\bundefined\b/.test(trimmed)
  ) {
    issues.push("contains_undefined");
  }
  if (/\bdata-brand\s*=/i.test(trimmed)) {
    issues.push("generated_data_brand_template");
  }
  if (
    /r=["']1\.4["'][^>]*opacity=["']0\.85["']|opacity=["']0\.85["'][^>]*r=["']1\.4["']/i.test(
      trimmed,
    )
  ) {
    issues.push("generated_corner_dot_placeholder");
  }
  if (/<text\b/i.test(trimmed)) {
    issues.push("letter_placeholder_text_element");
  }
  if (
    /<(?:script|foreignObject|iframe|object|embed)\b/i.test(trimmed) ||
    /\bon[a-z]+\s*=/i.test(trimmed) ||
    /javascript:/i.test(trimmed)
  ) {
    issues.push("unsafe_svg_markup");
  }
  if (/<image\b[^>]+data:image\/(?:png|jpeg|jpg|webp|gif)/i.test(trimmed)) {
    issues.push("embedded_raster_image");
  }
  if (
    !/<(?:path|polygon|polyline|circle|ellipse|rect|line|use)\b/i.test(trimmed)
  ) {
    issues.push("missing_vector_primitives");
  }
  if (!/\bviewBox\s*=/i.test(trimmed)) {
    issues.push("missing_viewbox");
  }
  return issues;
}

export function loadSourcesManifest() {
  if (!fs.existsSync(MANIFEST_PATH)) {
    return { schema: "", entries: {} };
  }
  return JSON.parse(fs.readFileSync(MANIFEST_PATH, "utf8"));
}

function summarizeSet(apps, fileIssuesByRelUrl) {
  const counts = {
    total: apps.length,
    product_mark: 0,
    catalog_icon: 0,
    suite_parent: 0,
    initials: 0,
    rejected_placeholder_or_broken: 0,
  };
  const initialsIds = [];
  const suiteParentIds = [];
  const rejectedIds = [];

  for (const app of apps) {
    const light = resolveAppLogo(app, "light");
    const dark = resolveAppLogo(app, "dark");

    const lightIssues =
      light.src && light.src.startsWith("/assets/")
        ? fileIssuesByRelUrl.get(light.src) || []
        : [];
    const darkIssues =
      dark.src && dark.src.startsWith("/assets/")
        ? fileIssuesByRelUrl.get(dark.src) || []
        : [];

    if (lightIssues.length > 0 || darkIssues.length > 0) {
      counts.rejected_placeholder_or_broken += 1;
      rejectedIds.push({
        id: app.id,
        issues: [...new Set([...lightIssues, ...darkIssues])],
      });
      continue;
    }

    const kind =
      light.kind === "initials" || dark.kind === "initials"
        ? "initials"
        : light.kind === "suite_parent" || dark.kind === "suite_parent"
          ? "suite_parent"
          : light.kind === "catalog_icon"
            ? "catalog_icon"
            : "product";
    if (kind === "product") counts.product_mark += 1;
    else if (kind === "catalog_icon") counts.catalog_icon += 1;
    else if (kind === "suite_parent") {
      counts.suite_parent += 1;
      suiteParentIds.push(app.id);
    } else {
      counts.initials += 1;
      initialsIds.push(app.id);
    }
  }

  counts.initials_share_pct = counts.total
    ? Number(((counts.initials / counts.total) * 100).toFixed(2))
    : 0;
  counts.covered_product_specific = counts.product_mark + counts.catalog_icon;
  return { counts, initialsIds, suiteParentIds, rejectedIds };
}

function auditAllSvgAssets() {
  const byHash = new Map();
  const fileIssuesByRelUrl = new Map();
  const brokenFiles = [];
  const placeholderFiles = [];

  const files = fs
    .readdirSync(ICONS_DIR)
    .filter((f) => f.endsWith(".svg"))
    .sort();

  for (const name of files) {
    const fullPath = path.join(ICONS_DIR, name);
    const relUrl = `/assets/icons/apps/${name}`;
    const raw = fs.readFileSync(fullPath, "utf8");
    const issues = auditSvgContent(raw);
    if (issues.length > 0) {
      fileIssuesByRelUrl.set(relUrl, issues);
      if (
        issues.some(
          (i) =>
            i === "generated_data_brand_template" ||
            i === "generated_corner_dot_placeholder" ||
            i === "letter_placeholder_text_element",
        )
      ) {
        placeholderFiles.push({ file: name, issues });
      } else {
        brokenFiles.push({ file: name, issues });
      }
    }
    const hash = crypto.createHash("sha256").update(raw).digest("hex");
    if (!byHash.has(hash)) byHash.set(hash, []);
    byHash.get(hash).push(name);
  }

  return {
    totalSvgFiles: files.length,
    duplicateGroups: [...byHash.values()].filter((g) => g.length > 1),
    brokenFiles,
    placeholderFiles,
    fileIssuesByRelUrl,
  };
}

export function selectTop200ActiveApps(activeApps, manifestEntries = null) {
  const entries = manifestEntries || loadSourcesManifest().entries || {};
  const byName = (a, b) =>
    String(a.name || a.id).localeCompare(String(b.name || b.id), undefined, {
      sensitivity: "base",
    });
  const isCurated = (app) => {
    const id = String(app?.id || "").toLowerCase();
    const entry = entries[id];
    return Boolean(
      entry &&
        typeof entry.source === "string" &&
        entry.source.trim() &&
        typeof entry.license === "string" &&
        entry.license.trim(),
    );
  };
  return [...(activeApps || [])]
    .sort((a, b) => {
      const aCurated = isCurated(a) ? 0 : 1;
      const bCurated = isCurated(b) ? 0 : 1;
      if (aCurated !== bCurated) return aCurated - bCurated;
      return byName(a, b);
    })
    .slice(0, 200);
}

export function buildCoverageReport() {
  const catalog = JSON.parse(
    zlib.gunzipSync(fs.readFileSync(CATALOG_PATH)).toString("utf8"),
  );
  const allApps = catalog.apps || [];
  const activeApps = allApps
    .filter((a) => (a.lifecycle && a.lifecycle.status) !== "sunset")
    .sort((a, b) =>
      String(a.name || a.id).localeCompare(String(b.name || b.id), undefined, {
        sensitivity: "base",
      }),
    );
  const manifest = loadSourcesManifest();
  const manifestEntries = manifest.entries || {};
  const top200 = selectTop200ActiveApps(activeApps, manifestEntries);

  const svgAudit = auditAllSvgAssets();
  const allSummary = summarizeSet(allApps, svgAudit.fileIssuesByRelUrl);
  const activeSummary = summarizeSet(activeApps, svgAudit.fileIssuesByRelUrl);
  const top200Summary = summarizeSet(top200, svgAudit.fileIssuesByRelUrl);
  const missingManifestTop200 = [];
  const top200Provenance = [];

  for (const app of top200) {
    const id = String(app.id || "").toLowerCase();
    const entry = manifestEntries[id];
    if (
      !entry ||
      typeof entry.source !== "string" ||
      !entry.source.trim() ||
      typeof entry.license !== "string" ||
      !entry.license.trim()
    ) {
      missingManifestTop200.push(id);
    } else {
      top200Provenance.push({
        id,
        name: app.name || id,
        source: entry.source,
        license: entry.license,
        light: entry.light,
        ...(entry.dark ? { dark: entry.dark } : {}),
      });
    }
  }

  return {
    schema: "connector-logo-coverage-report/v2",
    catalog_version: catalog.version || "",
    catalog_sha256: catalog.sha256 || "",
    bundled_registry_entries: Object.keys(APP_LOGOS).length,
    svg_asset_files: svgAudit.totalSvgFiles,
    broken_svg_count: svgAudit.brokenFiles.length,
    broken_svgs: svgAudit.brokenFiles,
    placeholder_svg_count: svgAudit.placeholderFiles.length,
    placeholder_svgs: svgAudit.placeholderFiles,
    duplicate_svg_groups_count: svgAudit.duplicateGroups.length,
    duplicate_svg_groups: svgAudit.duplicateGroups,
    top_200_missing_manifest_count: missingManifestTop200.length,
    top_200_missing_manifest_ids: missingManifestTop200,
    top_200: {
      ranking: "curated_enterprise_first_name_sort_active",
      ...top200Summary.counts,
      missing_ids: top200Summary.initialsIds,
      suite_parent_ids: top200Summary.suiteParentIds,
      rejected_ids: top200Summary.rejectedIds,
    },
    top_200_provenance: top200Provenance,
    active_catalog: activeSummary.counts,
    full_catalog: allSummary.counts,
    long_tail_initials_active: activeSummary.initialsIds,
  };
}

const isCli =
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isCli) {
  const checkOnly = process.argv.includes("--check");
  const report = buildCoverageReport();
  const rendered = `${JSON.stringify(report, null, 2)}\n`;
  if (checkOnly) {
    for (const target of [REPORT_PATH]) {
      const existing = fs.existsSync(target)
        ? fs.readFileSync(target, "utf8")
        : "";
      if (existing !== rendered) {
        console.error(
          `${path.relative(REPO_ROOT, target)} is out of date; re-run generate-connector-logo-coverage.mjs`,
        );
        process.exit(1);
      }
    }
  } else {
    fs.writeFileSync(REPORT_PATH, rendered, "utf8");
  }
  console.log(
    `logo-coverage: top200=${report.top_200.covered_product_specific}/${report.top_200.total} ` +
      `(initials=${report.top_200.initials}, suite_parent=${report.top_200.suite_parent}, rejected=${report.top_200.rejected_placeholder_or_broken}), ` +
      `broken=${report.broken_svg_count}, placeholders=${report.placeholder_svg_count}, ` +
      `dup_svg_groups=${report.duplicate_svg_groups_count}, missing_manifest=${report.top_200_missing_manifest_count}`,
  );
  if (
    report.top_200.initials > 0 ||
    report.top_200.suite_parent > 0 ||
    report.top_200.rejected_placeholder_or_broken > 0 ||
    report.broken_svg_count > 0 ||
    report.placeholder_svg_count > 0 ||
    report.duplicate_svg_groups_count > 0 ||
    report.top_200_missing_manifest_count > 0
  ) {
    process.exit(1);
  }
}
