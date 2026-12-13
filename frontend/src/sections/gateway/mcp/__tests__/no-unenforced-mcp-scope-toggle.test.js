import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

function collectSourceFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === "__tests__" || entry.name === "node_modules") continue;
      out.push(...collectSourceFiles(full));
    } else if (/\.(jsx?|tsx?)$/.test(entry.name) && !entry.name.includes(".test.")) {
      out.push(full);
    }
  }
  return out;
}

describe("MCP connect setup does not offer an unenforced visibility scope toggle", () => {
  it("contains no unenforced Connection visibility scope or Workspace apps only toggle in gateway UI", () => {
    const currentDir = path.dirname(fileURLToPath(import.meta.url));
    const gatewayDir = path.resolve(currentDir, "../..");
    const files = collectSourceFiles(gatewayDir);
    expect(files.length).toBeGreaterThan(0);

    const forbidden = [
      "Connection visibility scope",
      "My Personal + Workspace apps",
      "Workspace apps only",
      "buildUniversalMcpUrl",
      "future-agi-workspace",
    ];

    const hits = [];
    for (const file of files) {
      const text = fs.readFileSync(file, "utf8");
      for (const token of forbidden) {
        if (text.includes(token)) {
          hits.push(`${path.relative(gatewayDir, file)}: ${token}`);
        }
      }
    }

    expect(hits).toEqual([]);
  });
});
