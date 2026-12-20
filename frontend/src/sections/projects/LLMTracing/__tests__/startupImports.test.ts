import { readFileSync } from "node:fs";
import { join } from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

// The llm-tracing route paints its list first. These modules are only shown
// after a click, so the list's modules must load them on demand, never through
// a static import that puts them in the route's startup JavaScript.
const DEFERRED = [
  "LLMTracingTraceDetailDrawer",
  "LLMTracingSpanDetailDrawer",
  "TraceDetailDrawerV2",
  "CreateEnvironmentTestDialog",
];

const staticImports = (file: string) => {
  const source = readFileSync(
    join(process.cwd(), "src/sections/projects/LLMTracing", file),
    "utf8",
  );
  return [...source.matchAll(/^import\s[^;]*?from\s+["']([^"']+)["']/gm)].map(
    (match) => match[1],
  );
};

describe("llm-tracing startup imports", () => {
  it.each(["LLMTracingView.jsx", "TraceGrid.jsx", "SpanGrid.jsx"])(
    "%s loads the detail drawers and dialogs on demand",
    (file) => {
      const imports = staticImports(file);
      expect(imports.length).toBeGreaterThan(10);
      for (const name of DEFERRED) {
        expect(imports.filter((path) => path.endsWith(name))).toEqual([]);
      }
    },
  );
});
