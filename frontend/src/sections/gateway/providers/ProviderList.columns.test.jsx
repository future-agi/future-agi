import { describe, it, expect } from "vitest";
import fs from "node:fs";
import path from "node:path";

describe("ProviderList column minWidth budget at 1440px", () => {
  it("keeps total column minWidths within the 1148px desktop content width", () => {
    const src = fs.readFileSync(
      path.resolve(import.meta.dirname, "./ProviderList.jsx"),
      "utf8",
    );
    const colDefsStart = src.indexOf("const columnDefs = useMemo(");
    const colDefsEnd = src.indexOf("const gridContext = useMemo(", colDefsStart);
    const block = src.slice(colDefsStart, colDefsEnd);
    const widths = [...block.matchAll(/minWidth:\s*(\d+)/g)].map((m) => Number(m[1]));
    expect(widths.length).toBeGreaterThanOrEqual(8);
    const sum = widths.reduce((a, b) => a + b, 0);
    expect(sum).toBeLessThanOrEqual(1148);
  });
});
