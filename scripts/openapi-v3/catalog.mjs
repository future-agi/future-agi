import { execFileSync } from "node:child_process";
import { writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import yaml from "js-yaml";

export const snapshot = "scripts/openapi-v3/public-operations.json";
export const mcp = "futureagi/mcp_server/catalog/tools.yaml";

function operation({ method, path }) {
  if (
    !/^(GET|PUT|POST|DELETE|PATCH|HEAD|OPTIONS|TRACE)$/.test(method) ||
    typeof path !== "string" ||
    !/^\/\S*$/.test(path)
  )
    throw Error("Invalid catalog operation");
  return method + " " + path;
}

export function publicOperations(tools, { cli, sdk }) {
  const catalog = yaml.load(tools);
  if (
    !catalog.tools.length ||
    catalog.tools.length !== catalog.expected_tool_count ||
    !cli.length ||
    !sdk.length
  )
    throw Error("Incomplete public catalogs");
  return new Set([
    ...catalog.tools.map((tool) => operation(tool.operation)),
    ...[...cli, ...sdk].map((key) => {
      const [method, ...path] = key.split(" ");
      return operation({ method, path: path.join(" ") });
    }),
  ]);
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const sdkRef = "aa0e53e6dd127b8c97b12f368ade35ef986da98e";
  const cliVersion = "0.3.1";
  const url = `https://raw.githubusercontent.com/future-agi/futureagi-sdk/${sdkRef}/sdkgen/catalog/operations.yaml`;
  const { operations } = yaml.load(
    execFileSync("curl", ["-fsSL", url], { encoding: "utf8" }),
  );
  const { commands } = JSON.parse(
    execFileSync(
      "npx",
      ["--yes", "--package=@future-agi/cli@" + cliVersion, "fagi", "schema"],
      { maxBuffer: 16 * 1024 ** 2 },
    ),
  );
  const sdk = operations
    .filter((entry) => entry.surfaces.sdk)
    .map((entry) => operation(entry.operation));
  const cli = commands
    .filter((entry) => entry.http_path)
    .map((entry) => operation({ method: entry.method, path: entry.http_path }));
  if (!sdk.length || !cli.length) throw Error("Empty public catalog");
  const sorted = (keys) => [...new Set(keys)].sort();
  writeFileSync(
    new URL("public-operations.json", import.meta.url),
    JSON.stringify(
      { sdkRef, cliVersion, sdk: sorted(sdk), cli: sorted(cli) },
      null,
      2,
    ) + "\n",
  );
}
