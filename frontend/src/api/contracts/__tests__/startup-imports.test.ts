import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

// Every page loads the modules src/entry.js and src/main.jsx reach through
// static imports. The generated OpenAPI contract is several MB and must stay
// out of that graph: it loads on demand (openapi-contract-lazy.ts).
// Vitest runs from frontend/.
const frontendRoot = process.cwd();
const STARTUP_ROOTS = ["src/entry.js", "src/main.jsx"];
const CODE_FILE_RE = /\.(?:[cm]?js|jsx|ts|tsx)$/;
const RESOLVE_SUFFIXES = [
  "",
  ".js",
  ".jsx",
  ".ts",
  ".tsx",
  "/index.js",
  "/index.jsx",
  "/index.ts",
  "/index.tsx",
];
// Static `import ... from "x"`, `import "x"` and `export ... from "x"`; not
// `import("x")` and not type-only imports, which the build drops.
const STATIC_IMPORT_RE =
  /(?:^|[\s;}])(?:import|export)\s+(?!type\s)(?:[\w$*{}\s,]+?\s+from\s*)?["']([^"'\n]+)["']/g;

function resolveImport(importer: string, specifier: string): string | null {
  const bare = specifier.split("?")[0];
  let base: string;
  if (bare.startsWith("src/")) base = path.join(frontendRoot, bare);
  else if (bare.startsWith("."))
    base = path.resolve(path.dirname(importer), bare);
  else return null;
  for (const suffix of RESOLVE_SUFFIXES) {
    const candidate = base + suffix;
    if (
      CODE_FILE_RE.test(candidate) &&
      fs.existsSync(candidate) &&
      fs.statSync(candidate).isFile()
    ) {
      return candidate;
    }
  }
  return null;
}

function startupModules(): Set<string> {
  const seen = new Set<string>();
  const queue = STARTUP_ROOTS.map((root) => path.join(frontendRoot, root));
  while (queue.length) {
    const file = queue.pop() as string;
    if (seen.has(file)) continue;
    seen.add(file);
    const source = fs.readFileSync(file, "utf8");
    for (const match of source.matchAll(STATIC_IMPORT_RE)) {
      const resolved = resolveImport(file, match[1]);
      if (resolved && !seen.has(resolved)) queue.push(resolved);
    }
  }
  return new Set(
    [...seen].map((file) =>
      path.relative(frontendRoot, file).split(path.sep).join("/"),
    ),
  );
}

describe("startup import graph", () => {
  const modules = startupModules();

  it("reaches the API client and the read query routes", () => {
    expect(modules).toContain("src/utils/axios.js");
    expect(modules).toContain(
      "src/api/contracts/read-query-routes.generated.ts",
    );
    expect(modules).toContain("src/api/contracts/openapi-contract-lazy.ts");
  });

  it("does not include the generated OpenAPI contract or its validator", () => {
    expect(modules).not.toContain(
      "src/api/contracts/openapi-contract.generated.js",
    );
    expect(modules).not.toContain("src/api/contracts/openapi-contract.js");
  });
});
