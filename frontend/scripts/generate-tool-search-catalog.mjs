#!/usr/bin/env node
/* eslint-env node */
// Writes the tool search's packed list
// (src/sections/gateway/connectors/parity-tools-catalog.generated.js) from the
// connector catalog the API serves
// (futureagi/agentcc/connector_catalog/catalog.json.gz), so the search offers
// the apps the page lists, and no retired one.
//
//   node scripts/generate-tool-search-catalog.mjs          write the files
//   node scripts/generate-tool-search-catalog.mjs --check  fail when they differ
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { gunzipSync } from "node:zlib";

const HERE = dirname(fileURLToPath(import.meta.url));
const CATALOG = resolve(
  HERE,
  "../../futureagi/agentcc/connector_catalog/catalog.json.gz",
);
const OUT = resolve(
  HERE,
  "../src/sections/gateway/connectors/parity-tools-catalog.generated.js",
);
const POSTURE = { auto: "a", ask: "k", deny: "d" };

const compare = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const isLive = (record) =>
  !["sunset", "test"].includes(record?.lifecycle?.status);

function toolRow(tool, fallbackPosture) {
  const { method = "POST", path = "/" } = tool.operation || {};
  const hints = tool.annotations || {};
  const flags = [
    hints.readOnlyHint ? "1" : "0",
    hints.destructiveHint ? "1" : "0",
    hints.idempotentHint ? "1" : "0",
    POSTURE[tool.posture || fallbackPosture] || "k",
  ].join("");
  const params = Object.keys(tool.inputSchema?.properties || {});
  return [
    tool.name,
    tool.title || tool.name,
    tool.description || "",
    method,
    path,
    flags,
    params,
  ];
}

export function buildSearchCatalog(bundle) {
  const apps = new Map(bundle.apps.filter(isLive).map((app) => [app.id, app]));
  const providers = bundle.providers.filter(
    (provider) => isLive(provider) && apps.has(provider.app),
  );
  const rest = {};
  const remote = {};
  let toolCount = 0;
  for (const provider of [...providers].sort(
    (a, b) => compare(a.app, b.app) || compare(a.id, b.id),
  )) {
    if (provider.kind !== "rest" || Object.hasOwn(rest, provider.app)) continue;
    const items = provider.tools?.items || [];
    if (items.length === 0) continue;
    const posture = provider.tools?.defaultPosture;
    const origin = items.find((tool) => tool.inputSchema?.["x-origin"]);
    rest[provider.app] = [
      origin?.inputSchema["x-origin"] || "",
      items.map((tool) => toolRow(tool, posture)),
    ];
    toolCount += items.length;
  }
  for (const [id, app] of [...apps].sort((a, b) => compare(a[0], b[0]))) {
    if (Object.hasOwn(rest, id)) continue;
    const own = providers.filter((provider) => provider.app === id);
    const main = own.find((p) => p.id === app.defaultProvider) || own[0];
    if (!main) continue;
    remote[id] = {
      slug: id,
      name: app.name,
      adapterKind: main.kind === "vendor_local" ? "mcp-local" : "mcp-remote",
      mcpEndpoint: main.transport?.url || "",
      docsUrl: app.docsUrl || "",
      description: app.description || "",
    };
  }
  const stats = {
    version: bundle.version,
    connectorCount: apps.size,
    listedConnectorCount: apps.size,
    verifiedConnectorCount: 0,
    toolCount,
    catalogInlineToolCount: toolCount,
  };
  return { rest, remote, stats };
}

export function readBundle(file = CATALOG) {
  return JSON.parse(gunzipSync(readFileSync(file)).toString("utf8"));
}

const packed = (value) =>
  `JSON.parse(${JSON.stringify(JSON.stringify(value))})`;

export function renderModule({ rest, remote, stats }) {
  return `// Generated from the connector catalog. Do not edit: run
// node scripts/generate-tool-search-catalog.mjs

export const CATALOG_PARITY_STATS = Object.freeze(${JSON.stringify(stats)});
const PACKED_TOOLS = ${packed(rest)};
const POSTURES = { a: "auto", k: "ask", d: "deny" };
function unpackTools(packed) {
  const out = {};
  for (const [slug, [baseUrl, rows]] of Object.entries(packed)) {
    out[slug] = rows.map(([name, title, description, method, path, flags, params]) => ({
      name,
      title,
      description,
      method,
      path,
      baseUrl,
      readOnly: flags[0] === "1",
      destructive: flags[1] === "1",
      idempotent: flags[2] === "1",
      posture: POSTURES[flags[3]] || "ask",
      params,
    }));
  }
  return Object.freeze(out);
}
export const PARITY_APP_TOOLS = unpackTools(PACKED_TOOLS);
export const MCP_REMOTE_CONNECTORS = Object.freeze(${packed(remote)});
`;
}

function main(args) {
  const text = renderModule(buildSearchCatalog(readBundle()));
  if (!args.includes("--check")) {
    writeFileSync(OUT, text);
    return 0;
  }
  if (readFileSync(OUT, "utf8") === text) return 0;
  process.stderr.write(
    "The tool search does not match the connector catalog. Run node scripts/generate-tool-search-catalog.mjs\n",
  );
  return 1;
}

if (import.meta.url === pathToFileURL(process.argv[1] || "").href) {
  process.exitCode = main(process.argv.slice(2));
}
