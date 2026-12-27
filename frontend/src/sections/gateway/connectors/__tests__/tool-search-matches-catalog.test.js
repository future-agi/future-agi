import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import {
  buildSearchCatalog,
  readBundle,
  renderModule,
} from "../../../../../scripts/generate-tool-search-catalog.mjs";
import { MCP_REMOTE_CONNECTORS } from "../parity-tools-catalog.generated";
import {
  buildVirtualMcpBundlePlan,
  routeCatalogTools,
} from "../tool-router-client";

const HERE = dirname(fileURLToPath(import.meta.url));

describe("the tool search and the connector catalog", () => {
  const bundle = readBundle();
  const retired = bundle.apps.filter(
    (app) => app.lifecycle.status === "sunset",
  );
  const listed = new Set(
    bundle.apps
      .filter((app) => app.lifecycle.status !== "sunset")
      .map((app) => app.id),
  );

  it("is generated from the catalog in the repository", () => {
    const file = resolve(HERE, "../parity-tools-catalog.generated.js");
    expect(
      readFileSync(file, "utf8") === renderModule(buildSearchCatalog(bundle)),
      "run node scripts/generate-tool-search-catalog.mjs",
    ).toBe(true);
  });

  it("offers no tool of an app that is no longer listed", () => {
    expect(retired.length).toBeGreaterThan(0);
    for (const query of [
      "create a QuickBooks invoice",
      "upload object to AWS S3",
      "send a Telegram message",
      "list YouTube videos",
      "find an employee in BambooHR",
      "send an SMS with Twilio",
    ]) {
      const { matches } = routeCatalogTools(query, { topK: 25 });
      expect(matches.filter((m) => !listed.has(m.connector))).toEqual([]);
    }
    expect(
      Object.keys(MCP_REMOTE_CONNECTORS).filter((id) => !listed.has(id)),
    ).toEqual([]);
  });

  it("starts a new bundle with listed apps only", () => {
    const plan = buildVirtualMcpBundlePlan({});
    expect(plan.connectors.length).toBe(3);
    expect(plan.connectors.filter((id) => !listed.has(id))).toEqual([]);
  });
});
