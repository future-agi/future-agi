import { readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// A2: "Try again" (not Retry). No sentence an MCP screen shows says retry.
// The Try a tool page is checked on its own.
const ROOT = dirname(fileURLToPath(import.meta.url));
const SKIP = new Set(["playground/PlaygroundTab.jsx"]);

function sources(dir) {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    if (!/\.jsx?$/.test(name) || /\.test\.jsx?$/.test(name)) return [];
    return SKIP.has(relative(ROOT, path)) ? [] : [path];
  });
}

describe("MCP words (A2)", () => {
  it("never tells the user to retry", () => {
    const offenders = [];
    for (const path of sources(ROOT)) {
      const code = readFileSync(path, "utf8")
        .replace(/\/\*[\s\S]*?\*\//g, "")
        .replace(/^\s*\/\/.*$/gm, "");
      // A quoted string with a space in it is copy, not a key like `retry:`.
      for (const [text] of code.matchAll(/(["`])(?:(?!\1).)* (?:(?!\1).)*\1/g))
        if (/\bretr(y|ied|ying)\b/i.test(text))
          offenders.push(`${relative(ROOT, path)}: ${text}`);
      // JSX text between tags.
      for (const [text] of code.matchAll(
        />[^<>{}()?:;=]*\bretr(y|ied|ying)\b[^<>{}()?:;=]*</gi,
      ))
        offenders.push(`${relative(ROOT, path)}: ${text}`);
    }
    expect(offenders).toEqual([]);
  });
});
