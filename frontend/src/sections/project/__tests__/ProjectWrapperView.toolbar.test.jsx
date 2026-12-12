import { describe, it, expect } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

describe("ProjectWrapperView responsive toolbar", () => {
  it("wraps outer toolbar and avoids fixed 250px minWidth on xs viewports", () => {
    const dir = path.dirname(fileURLToPath(import.meta.url));
    const filePath = path.resolve(dir, "../ProjectWrapperView.jsx");
    const source = fs.readFileSync(filePath, "utf8");
    expect(source).toContain('flexWrap: "wrap"');
    expect(source).toContain('minWidth: { xs: 0, sm: "250px" }');
  });
});
