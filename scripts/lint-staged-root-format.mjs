#!/usr/bin/env node
import { existsSync } from "node:fs";
import { resolveFrontendTool } from "./resolve-frontend-tool.mjs";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const rootDir = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);
const prettier = resolveFrontendTool(
  path.join(rootDir, "frontend"),
  "prettier",
);

if (!prettier) {
  console.error('Missing prettier. Run "yarn --cwd frontend install" first.');
  process.exit(1);
}

const extensions = new Set([
  ".js",
  ".cjs",
  ".mjs",
  ".json",
  ".yaml",
  ".yml",
  ".md",
  ".mdx",
]);
const files = process.argv
  .slice(2)
  .map((file) => (path.isAbsolute(file) ? file : path.join(rootDir, file)))
  .filter((file) => existsSync(file))
  .map((file) => path.relative(rootDir, file))
  .filter((file) => extensions.has(path.extname(file)))
  .filter((file) => !file.startsWith(`frontend${path.sep}`))
  .filter((file) => !file.startsWith(path.join("api_contracts", "openapi")))
  // This snapshot is sha256-pinned and must stay byte-identical to its EE and Console
  // copies. It is updated by the coordinated contract step, not a generic formatter.
  // Staged safety checks and the gateway wall checksum test still cover this file.
  .filter(
    (file) =>
      file !==
      path.join(
        "services",
        "omega-gateway",
        "manifest",
        "console-route-manifest.v1.json",
      ),
  );

const uniqueFiles = [...new Set(files)];
if (uniqueFiles.length === 0) process.exit(0);

const result = spawnSync(
  process.execPath,
  [prettier, "--write", ...uniqueFiles],
  {
    cwd: rootDir,
    stdio: "inherit",
  },
);

process.exit(result.status ?? 1);
