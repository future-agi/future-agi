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

/** Return the enclosing `{ ... }` object literal containing `index`, or null. */
function enclosingObjectBlock(text, index) {
  let depth = 0;
  let start = -1;
  for (let i = index; i >= 0; i -= 1) {
    const ch = text[i];
    if (ch === "}") depth += 1;
    else if (ch === "{") {
      if (depth === 0) {
        start = i;
        break;
      }
      depth -= 1;
    }
  }
  if (start === -1) return null;
  depth = 0;
  for (let i = start; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return text.slice(start, i + 1);
    }
  }
  return null;
}

describe("Omega browser credentials guard", () => {
  it("never sends credentials: 'include' from any Omega page source file", () => {
    const offenders = [];
    for (const file of walkSourceFiles(OMEGA_ROOT)) {
      const text = fs.readFileSync(file, "utf8");
      if (/credentials\s*:[^,}]*['"`]include['"`]/.test(text)) {
        offenders.push(path.relative(OMEGA_ROOT, file));
      }
    }
    expect(offenders).toEqual([]);
  });

  it("keeps every no-cors probe on credentials: 'omit'", () => {
    const matchedFiles = new Set();
    const offenders = [];
    for (const file of walkSourceFiles(OMEGA_ROOT)) {
      const text = fs.readFileSync(file, "utf8");
      const rel = path.relative(OMEGA_ROOT, file);
      for (const match of text.matchAll(/mode\s*:[^,}]*['"`]no-cors['"`]/g)) {
        const block = enclosingObjectBlock(text, match.index);
        if (!block) {
          offenders.push(rel);
          continue;
        }
        matchedFiles.add(rel);
        const literalOmit = /credentials\s*:\s*['"`]omit['"`]/.test(block);
        const conditionalOmit =
          /mode\s*:\s*[^,}]+\?\s*['"`]same-origin['"`]\s*:\s*['"`]no-cors['"`]/.test(
            block,
          ) &&
          /credentials\s*:\s*[^,}]+\?\s*['"`]same-origin['"`]\s*:\s*['"`]omit['"`]/.test(
            block,
          );
        if (!literalOmit && !conditionalOmit) {
          offenders.push(rel);
        }
      }
    }
    expect(matchedFiles.has("embed/diagnosis.js")).toBe(true);
    expect(matchedFiles.has("console/console-answer.js")).toBe(true);
    expect(offenders).toEqual([]);
  });
});
