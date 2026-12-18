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
const ICONS_DIR = path.join(REPO_ROOT, "frontend/public/assets/icons/apps");
const REPORT_PATH = path.join(
  REPO_ROOT,
  "agentcc-gateway/catalog/connectors/logo-coverage-report.json",
);

function summarizeSet(apps) {
  const counts = {
    total: apps.length,
    product_mark: 0,
    catalog_icon: 0,
    suite_parent: 0,
    initials: 0,
  };
  const initialsIds = [];
  const suiteParentIds = [];
  for (const app of apps) {
    const light = resolveAppLogo(app, "light");
    const dark = resolveAppLogo(app, "dark");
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
  return { counts, initialsIds, suiteParentIds };
}

function findDuplicateSvgGroups() {
  const byHash = new Map();
  const files = fs
    .readdirSync(ICONS_DIR)
    .filter((f) => f.endsWith(".svg"))
    .sort();
  for (const name of files) {
    const hash = crypto
      .createHash("sha256")
      .update(fs.readFileSync(path.join(ICONS_DIR, name)))
      .digest("hex");
    if (!byHash.has(hash)) byHash.set(hash, []);
    byHash.get(hash).push(name);
  }
  return {
    totalSvgFiles: files.length,
    duplicateGroups: [...byHash.values()].filter((g) => g.length > 1),
  };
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
  const top200 = activeApps.slice(0, 200);

  const allSummary = summarizeSet(allApps);
  const activeSummary = summarizeSet(activeApps);
  const top200Summary = summarizeSet(top200);
  const dupAudit = findDuplicateSvgGroups();

  return {
    schema: "connector-logo-coverage-report/v1",
    catalog_version: catalog.version || "",
    catalog_sha256: catalog.sha256 || "",
    bundled_registry_entries: Object.keys(APP_LOGOS).length,
    svg_asset_files: dupAudit.totalSvgFiles,
    duplicate_svg_groups_count: dupAudit.duplicateGroups.length,
    duplicate_svg_groups: dupAudit.duplicateGroups,
    top_200: {
      ranking: "marketplace_default_name_sort_active",
      ...top200Summary.counts,
      missing_ids: top200Summary.initialsIds,
      suite_parent_ids: top200Summary.suiteParentIds,
    },
    active_catalog: activeSummary.counts,
    full_catalog: allSummary.counts,
    long_tail_initials_active: activeSummary.initialsIds,
  };
}

const isCli =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isCli) {
  const checkOnly = process.argv.includes("--check");
  const report = buildCoverageReport();
  const rendered = `${JSON.stringify(report, null, 2)}\n`;
  if (checkOnly) {
    const existing = fs.existsSync(REPORT_PATH)
      ? fs.readFileSync(REPORT_PATH, "utf8")
      : "";
    if (existing !== rendered) {
      console.error(
        "logo-coverage-report.json is out of date; re-run generate-connector-logo-coverage.mjs",
      );
      process.exit(1);
    }
  } else {
    fs.writeFileSync(REPORT_PATH, rendered, "utf8");
  }
  console.log(
    `logo-coverage: top200=${report.top_200.covered_product_specific}/${report.top_200.total} ` +
      `(initials=${report.top_200.initials}, suite_parent=${report.top_200.suite_parent}), ` +
      `active_initials=${report.active_catalog.initials}/${report.active_catalog.total} (${report.active_catalog.initials_share_pct}%), ` +
      `dup_svg_groups=${report.duplicate_svg_groups_count}`,
  );
  if (
    report.top_200.initials > 0 ||
    report.top_200.suite_parent > 0 ||
    report.duplicate_svg_groups_count > 0
  ) {
    process.exit(1);
  }
}
