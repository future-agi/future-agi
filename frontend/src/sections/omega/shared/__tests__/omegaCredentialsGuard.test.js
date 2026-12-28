import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const OMEGA_ROOT = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../..",
);
const SOURCE_EXTS = new Set([".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"]);

function walkSourceFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (
      entry.name === "__tests__" ||
      entry.name === "e2e" ||
      entry.name === "node_modules"
    ) {
      continue;
    }
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...walkSourceFiles(full));
    } else if (
      SOURCE_EXTS.has(path.extname(entry.name)) &&
      !/\.(test|spec)\.[^.]+$/.test(entry.name)
    ) {
      out.push(full);
    }
  }
  return out;
}

describe("Omega browser credentials guard", () => {
  it("never sends credentials: 'include' from any Omega page source file", () => {
    const offenders = [];
    for (const file of walkSourceFiles(OMEGA_ROOT)) {
      const text = fs.readFileSync(file, "utf8");
      if (/credentials\s*:\s*['"`]include['"`]/.test(text)) {
        offenders.push(path.relative(OMEGA_ROOT, file));
      }
    }
    expect(offenders).toEqual([]);
  });

  it("keeps every no-cors probe on credentials: 'omit'", () => {
    const offenders = [];
    for (const file of walkSourceFiles(OMEGA_ROOT)) {
      const text = fs.readFileSync(file, "utf8");
      const matches = text.matchAll(/fetch\s*\([^)]*\{[\s\S]{0,400}?\}/g);
      for (const [block] of matches) {
        if (!/mode\s*:[^,}]*['"`]no-cors['"`]/.test(block)) continue;
        // Either literal credentials: "omit" or conditional `sameOrigin ? "same-origin" : "omit"`
        // paired with `mode: sameOrigin ? "same-origin" : "no-cors"`.
        const literalOmit = /credentials\s*:\s*['"`]omit['"`]/.test(block);
        const conditionalOmit =
          /mode\s*:\s*[^,}]+\?\s*['"`]same-origin['"`]\s*:\s*['"`]no-cors['"`]/.test(
            block,
          ) &&
          /credentials\s*:\s*[^,}]+\?\s*['"`]same-origin['"`]\s*:\s*['"`]omit['"`]/.test(
            block,
          );
        if (!literalOmit && !conditionalOmit) {
          offenders.push(path.relative(OMEGA_ROOT, file));
        }
      }
    }
    expect(offenders).toEqual([]);
  });
});
