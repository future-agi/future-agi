import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// Connect via Universal MCP once offered a "Connection visibility scope"
// choice. It only renamed the local server alias: the URL and the key stayed
// the same, so a "Workspace apps only" client still saw every app the key
// allowed. Access is set by the gateway key or the virtual server in the URL.
// This guard keeps an unenforced scope choice from coming back in gateway UI.

function collectSourceFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (entry.name === "__tests__" || entry.name === "node_modules") continue;
      out.push(...collectSourceFiles(full));
    } else if (
      /\.(jsx?|tsx?)$/.test(entry.name) &&
      !entry.name.includes(".test.")
    ) {
      out.push(full);
    }
  }
  return out;
}

describe("MCP connect setup does not offer an unenforced visibility scope", () => {
  it("has no Connection visibility scope or Workspace apps only choice in gateway UI", () => {
    const currentDir = path.dirname(fileURLToPath(import.meta.url));
    const gatewayDir = path.resolve(currentDir, "../..");
    const files = collectSourceFiles(gatewayDir);
    expect(files.length).toBeGreaterThan(0);

    const forbidden = [
      "Connection visibility scope",
      "My Personal + Workspace apps",
      "Workspace apps only",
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
